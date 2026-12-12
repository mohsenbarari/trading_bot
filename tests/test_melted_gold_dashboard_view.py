"""Stage 6 melted-gold forecast center: layout, units, escaping and wiring.

The assertions run against the realistic payload stored in
``tests/fixtures/melted_gold_view_sample.json`` (live intelligence sidecar plus
the offline research report) so every displayed number is traceable.
"""

from __future__ import annotations

import copy
import glob
import importlib.util
import json
from pathlib import Path
import re
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = REPO_ROOT / "apps" / "coin_rate_estimator"
for _candidate in (
    str(REPO_ROOT),
    "/usr/lib/python3/dist-packages",
    "/usr/local/lib/python3/dist-packages",
):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

from core.market_intelligence import melted_gold_dashboard_view as view  # noqa: E402
from core.market_intelligence.private_gold_bubble_reference import (  # noqa: E402
    BUBBLE_REFERENCE_POLICY,
)


FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "melted_gold_view_sample.json"

ROOT_MARKER = 'id="melted-gold-center"'
TITLE = "پیش‌بینی قیمت آب‌شده · کاغذ فردا"
SECTION_IDS = (
    "mg-now",
    "mg-forecast",
    "mg-drivers",
    "mg-submarkets",
    "mg-pulse",
    "mg-trust",
    "private-gold-research",
)
HORIZON_KEYS = ("15m", "2h", "1d", "7d")
SUBMARKET_LABELS = (
    "کاغذ روز",
    "نقد حاضر",
    "فیزیکی فردا",
    "کاغذ شنا فردا",
    "معکوس فردا · خرید",
    "معکوس فردا · فروش",
)
WEAK_WARNING = (
    "در عمل جهت این بازه کمتر از نیمی از موارد درست بوده است؛ "
    "به جهت آن تکیه نکنید و عدد را با احتیاط ببینید."
)
EXPERIMENTAL_WARNING = (
    "این بازه آزمایشی است و هنوز با دادهٔ واقعی اعتبارسنجی نشده است."
)


def _fixture() -> tuple[dict, dict]:
    document = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return (
        document["private_gold_intelligence"],
        document["private_gold_research"],
    )


def _card(center: str, key: str) -> str:
    """Return the markup of a single forecast card."""

    marker = center.index(f'data-horizon="{key}"')
    start = center.rindex('<article class="mg-fc', 0, marker)
    return center[start : center.index("</article>", start)]


class MeltedGoldViewRenderTests(unittest.TestCase):
    """The centre renders the fixture payload with Toman-only units."""

    @classmethod
    def setUpClass(cls) -> None:
        intel, research = _fixture()
        cls.intel = intel
        cls.research = research
        cls.center = view.render_melted_gold_forecast_center(intel, research)

    def test_full_render_contains_every_section_and_navigation_target(self) -> None:
        center = self.center
        self.assertIn(ROOT_MARKER, center)
        self.assertIn(TITLE, center)
        self.assertTrue(
            center.startswith('<section id="melted-gold-center" class="mg-root"')
        )
        self.assertTrue(center.endswith("</section>"))
        for section_id in SECTION_IDS:
            self.assertIn(f'id="{section_id}"', center)
            self.assertIn(f'data-mg-jump="{section_id}"', center)
        for key in HORIZON_KEYS:
            self.assertIn(f'data-horizon="{key}"', center)
        for label in SUBMARKET_LABELS:
            self.assertIn(label, center)
        for marker in (
            "مرکز پیش‌بینی طلای آب‌شده",
            "بازار مرجع",
            "نمودار زندهٔ آب‌شده ↗",
            "اعتبار مدل",
            "نبض کانال",
        ):
            self.assertIn(marker, center)

    def test_only_one_level_of_sections_and_none_inside_research(self) -> None:
        center = self.center
        self.assertEqual(center.count("<section"), 8)
        research = center[center.index('id="private-gold-research"') :]
        self.assertEqual(research.count("<section"), 0)
        # Only the research section's own closing tag plus the root's.
        self.assertEqual(research.count("</section>"), 2)

    def test_no_raw_bps_unit_survives(self) -> None:
        self.assertNotIn("bps", self.center.lower())

    def test_forecasts_are_rounded_and_channel_price_is_exact(self) -> None:
        self.assertIn("۱۱۴,۸۷۲,۰۰۰", _card(self.center, "15m"))
        self.assertIn("۱۱۴,۸۵۰,۰۰۰", self.center)
        self.assertNotIn("۱۱۴,۸۷۱,۹۳۸", self.center)
        mutated = copy.deepcopy(self.intel)
        mutated["horizons"]["15m"]["pred_target_price_toman"] = 114_875_959
        center = view.render_melted_gold_forecast_center(mutated, None)
        self.assertIn("۱۱۴,۸۷۶,۰۰۰", _card(center, "15m"))

    def test_verdict_uses_toman_and_handles_both_directions(self) -> None:
        # Fixture: channel 114,850,000 vs fair 114,932,854 -> -7.21 bps.
        self.assertIn("قیمت کانال در محدودهٔ ارزش منصفانه است", self.center)
        self.assertIn("۸۳,۰۰۰ تومان", self.center)
        self.assertIn("پایین‌تر از قیمت برابری جهانی است", self.center)

        mutated = copy.deepcopy(self.intel)
        fair = mutated["fair_value"]
        fair["mispricing_vs_nowcast_toman"] = 148_688
        fair["mispricing_vs_nowcast_bps"] = 12.94
        expensive = view.render_melted_gold_forecast_center(mutated, None)
        self.assertIn("بالاتر از ارزش منصفانه است", expensive)
        self.assertIn("۱۴۹,۰۰۰ تومان", expensive)
        self.assertIn("mg-tone-expensive", expensive)

        fair["mispricing_vs_nowcast_toman"] = -148_688
        fair["mispricing_vs_nowcast_bps"] = -12.94
        cheap = view.render_melted_gold_forecast_center(mutated, None)
        self.assertIn("پایین‌تر از ارزش منصفانه است", cheap)
        self.assertIn("mg-tone-cheap", cheap)

    def test_reliability_columns_follow_the_live_calibration(self) -> None:
        weak_card = _card(self.center, "15m")
        self.assertIn("۴۶٪", weak_card)
        self.assertIn("mg-q-weak", weak_card)
        self.assertIn(WEAK_WARNING, weak_card)
        self.assertIn("۱۴۴ نمونهٔ سررسیده", weak_card)
        self.assertIn("≈ ۱۶۰,۰۰۰ تومان", weak_card)

        pending_card = _card(self.center, "1d")
        self.assertIn("در انتظار اولین سررسید", pending_card)
        self.assertIn("mg-q-none", pending_card)
        self.assertIn("۱۵۱ پیش‌بینی ثبت شده", pending_card)
        self.assertNotIn(WEAK_WARNING, pending_card)

        weekly_card = _card(self.center, "7d")
        self.assertIn(EXPERIMENTAL_WARNING, weekly_card)
        self.assertIn("آزمایشی", weekly_card)

    def test_tiny_samples_are_not_presented_as_reliable(self) -> None:
        mutated = copy.deepcopy(self.intel)
        mutated["calibration"]["horizons"]["1d"].update(
            {"matured_samples": 2, "live_directional_accuracy": 1.0}
        )
        card = _card(view.render_melted_gold_forecast_center(mutated, None), "1d")
        self.assertIn("۱۰۰٪", card)
        self.assertIn("فقط ۲ نمونه؛ هنوز قابل اتکا نیست", card)
        self.assertIn("mg-q-none", card)
        self.assertNotIn("mg-q-good", card)

    def test_driver_bars_are_integer_percentages_within_bounds(self) -> None:
        widths = re.findall(r'style="width:(\d+)%"', self.center)
        self.assertTrue(widths)
        for width in widths:
            self.assertGreaterEqual(int(width), 6)
            self.assertLessEqual(int(width), 100)
        self.assertIn('id="mg-drivers-now"', self.center)
        for key in HORIZON_KEYS:
            self.assertIn(f'id="mg-drivers-{key}"', self.center)
        self.assertIn("+۷۵,۰۰۰", self.center)
        self.assertIn("-۴۸,۰۰۰", self.center)

    def test_pulse_metrics_are_translated_to_toman_and_percent(self) -> None:
        self.assertIn("پالس خرید فعال در کانال", self.center)
        self.assertIn("۲۱ مورد", self.center)
        self.assertIn("۶۲ مورد", self.center)
        self.assertIn("+۶,۰۰۰ / +۸,۰۰۰ تومان", self.center)
        self.assertIn("۰٫۱۶ از ۱", self.center)
        self.assertNotIn("adaptive_pulse_2d_15m_bps", self.center)

    def test_trust_table_reports_samples_accuracy_and_bias_in_toman(self) -> None:
        trust = self.center[
            self.center.index('id="mg-trust"') : self.center.index(
                'id="private-gold-research"'
            )
        ]
        self.assertIn("پیش‌بینی‌های سررسیده", trust)
        self.assertIn("<td>۱۵۰</td>", trust)
        self.assertIn("۹۵٪", trust)
        self.assertIn("+۱۴,۰۰۰", trust)
        self.assertIn("ارزش منصفانهٔ لحظه‌ای", trust)

    def test_research_section_is_collapsed_and_labelled_as_not_live(self) -> None:
        research = self.center[self.center.index('id="private-gold-research"') :]
        self.assertIn('<details class="mg-details" data-mg-details="research">', research)
        self.assertNotIn("data-mg-details=\"research\" open", research)
        self.assertIn("این بخش پیش‌بینی زنده نیست", research)
        self.assertIn("آزمون پژوهشی سه‌مسیره", research)
        self.assertIn("آرشیو خبری در دسترس نیست", research)
        self.assertIn("جایگزین بازار", research)
        self.assertIn("مبنای قیمت ثابت", research)
        first_row = research.split("۱۵ دقیقه</td>", 1)[1].split("</tr>", 1)[0]
        self.assertIn("مزیتی نسبت به فرض «بدون تغییر» ندارد", first_row)
        self.assertIn("۱۱۴,۸۰۰,۰۰۰", research)
        self.assertIn("شواهد ناکافی", research)
        self.assertIn("خطای مدل", research)


class MeltedGoldViewFallbackTests(unittest.TestCase):
    """Degraded payloads never raise and never invent numbers."""

    def test_research_only_renders_notice_and_section_seven(self) -> None:
        _intel, research = _fixture()
        center = view.render_melted_gold_forecast_center(None, research)
        self.assertIn(ROOT_MARKER, center)
        self.assertIn("پیش‌بینی زندهٔ آب‌شده در این لحظه در دسترس نیست", center)
        self.assertIn("مدل زنده فعلاً خروجی ندارد", center)
        self.assertIn('id="private-gold-research"', center)
        self.assertNotIn('id="mg-forecast"', center)
        self.assertIn('data-mg-jump="private-gold-research"', center)
        for live_id in (
            "mg-now",
            "mg-forecast",
            "mg-drivers",
            "mg-submarkets",
            "mg-pulse",
            "mg-trust",
        ):
            self.assertNotIn(f'data-mg-jump="{live_id}"', center)

    def test_invalid_inputs_render_nothing(self) -> None:
        _intel, research = _fixture()
        for intel in (None, {}, "x", [], {"status": "NO_DATA"}, {"status": "ERROR"}):
            self.assertEqual(view.render_melted_gold_forecast_center(intel, None), "")
            self.assertEqual(view.render_melted_gold_forecast_center(intel, {}), "")
            self.assertEqual(
                view.render_melted_gold_forecast_center(intel, {"horizons": []}), ""
            )
        self.assertNotEqual(view.render_melted_gold_forecast_center(None, research), "")

    def test_dynamic_labels_are_escaped(self) -> None:
        intel, _research = _fixture()
        payload = "<script>alert(1)</script>"
        intel = copy.deepcopy(intel)
        intel["fair_value"]["top_drivers"][0]["label_fa"] = payload
        first_submarket = next(iter(intel["submarket_fair_values"].values()))
        first_submarket["label_fa"] = payload
        intel["syndicate_pulse"]["label_fa"] = payload
        center = view.render_melted_gold_forecast_center(intel, None)
        self.assertIn("&lt;script&gt;", center)
        self.assertNotIn("<script>", center)
        self.assertNotIn("</script>", center)
        self.assertEqual(center.count("&lt;script&gt;"), 3)

    def test_garbage_values_render_a_dash_instead_of_raising(self) -> None:
        intel = {
            "status": "OK",
            "generated_at_utc": "not-a-date",
            "bar_end_utc": None,
            "fair_value": {
                "channel_price_toman": "lots",
                "nowcast_fair_price_toman": float("nan"),
                "parity_price_toman": True,
                "observed_basis_toman": None,
                "mispricing_vs_nowcast_toman": float("inf"),
                "mispricing_vs_nowcast_bps": "x",
                "xau_eff_usd": "x",
                "fx_eff_toman": None,
                "top_drivers": [
                    {
                        "label_fa": None,
                        "family_label_fa": 5,
                        "impact_toman": "abc",
                        "impact_bps": float("nan"),
                        "direction": 7,
                    }
                ],
            },
            "syndicate_pulse": {
                "alert_level": None,
                "label_fa": None,
                "lot3_buy_minus_sell_15m": "x",
                "odd_10k_ending_share_15m": True,
                "adaptive_pulse_2d_15m_bps": None,
                "adaptive_pulse_7d_15m_bps": float("-inf"),
                "adaptive_regime_churn_2d_vs_21d": "x",
            },
            "submarket_fair_values": {
                "X": {
                    "label_fa": None,
                    "fair_price_toman": "no",
                    "latest_observed_price_toman": None,
                    "deviation_toman": True,
                    "ingress_quarantine_band_toman": float("nan"),
                }
            },
            "horizons": {
                "15m": {
                    "pred_target_price_toman": "abc",
                    "direction": None,
                    "confidence_tier": 3,
                },
                "2h": {"pred_target_price_toman": float("nan")},
                "1d": {},
                "7d": {"pred_target_price_toman": True},
            },
            "calibration": {
                "status": None,
                "label_fa": 5,
                "horizons": {
                    "15m": {
                        "matured_samples": "x",
                        "pending_samples": float("nan"),
                        "live_directional_accuracy": True,
                        "live_mae_bps": "nan",
                        "applied_bias_bps": None,
                    }
                },
            },
        }
        center = view.render_melted_gold_forecast_center(intel, None)
        self.assertIn(ROOT_MARKER, center)
        self.assertIn(view.NO_DATA, center)
        self.assertIn("بدون مظنه", center)
        self.assertIn("وضعیت نبض کانال نامشخص است", center)
        self.assertIn("mg-fc mg-tone-flat", center)
        self.assertNotIn("nan", center.lower())
        self.assertNotIn("inf", center.lower())
        widths = re.findall(r'style="width:(\d+)%"', center)
        for width in widths:
            self.assertGreaterEqual(int(width), 6)
            self.assertLessEqual(int(width), 100)


def _load_live_server() -> object:
    """Import the dashboard module with an explicit, documented sys.path."""

    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    _ensure_dashboard_dependencies()
    try:
        import live_server as module  # noqa: PLC0415 - intentional late import
    except ModuleNotFoundError:
        for candidate in (
            "/usr/lib/python3/dist-packages",
            "/usr/local/lib/python3/dist-packages",
        ):
            if Path(candidate).is_dir() and candidate not in sys.path:
                sys.path.append(candidate)
        import live_server as module  # noqa: PLC0415
    return module


def _ensure_dashboard_dependencies() -> None:
    """The dashboard imports ``jdatetime`` for Jalali *display* strings.

    The host dist-packages provide ``pydantic`` but not ``jdatetime``; the
    research venv named in the Stage 6 runbook provides it (and the same
    interpreter also carries the dashboard's other optional runtime packages).
    Probe it instead of silently skipping dashboard assertions.
    """

    if importlib.util.find_spec("jdatetime") is not None:
        return
    for pattern in (
        "/srv/trading-bot/market-data/ml-venv/lib/python3*/site-packages",
        "/root/tb-test-venv/lib/python3*/site-packages",
    ):
        for candidate in sorted(glob.glob(pattern), reverse=True):
            if not Path(candidate, "jdatetime").is_dir():
                continue
            if candidate not in sys.path:
                sys.path.append(candidate)
            if importlib.util.find_spec("jdatetime") is not None:
                return


class MeltedGoldViewPageTests(unittest.TestCase):
    """The dashboard page wires the Stage 6 assets and composition order."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def _state(self) -> dict:
        intel, research = _fixture()
        return {
            "private_gold_intelligence": intel,
            "private_gold_research": research,
        }

    def test_command_center_orders_the_forecast_zone_first(self) -> None:
        command_center = self.live_server.render_unified_gold_command_center(self._state())
        self.assertIn('data-intel-zone="forecast"', command_center)
        self.assertIn('data-intel-zone="markets"', command_center)
        self.assertLess(
            command_center.index('data-intel-zone="forecast"'),
            command_center.index('data-intel-zone="markets"'),
        )
        self.assertIn("gold-command-center", command_center)
        self.assertIn('href="#mg-now"', command_center)
        self.assertLess(
            command_center.index("نمودار تعاملی"),
            command_center.index('data-intel-zone="forecast"'),
        )
        self.assertIn("پیش‌بینی آب‌شده", command_center)
        self.assertNotIn("پیش‌بینی آب‌شده و زیربازارها", command_center)

    def test_exec_strip_drops_the_duplicated_melted_gold_cards(self) -> None:
        command_center = self.live_server.render_unified_gold_command_center(self._state())
        for removed in (
            "چشم‌انداز ۴ افق آب‌شده",
            "ارزش منصفانه آب‌شده",
            "پالس کانال و رویداد کلیدی",
        ):
            self.assertNotIn(removed, command_center)
        markets_zone = command_center.split('data-intel-zone="markets"')[1]
        self.assertIn("رویداد کلیدی پیش‌رو", markets_zone)
        self.assertNotIn("gold-pulse-badge", markets_zone)
        self.assertIn("intel-exec-strip", markets_zone)

    def test_page_inlines_the_center_css_and_javascript(self) -> None:
        page = self.live_server.render_page({"settlements": {}}, estimate_fragment=False)
        self.assertIn(b".mg-root {", page)
        self.assertIn(b"window.mgRestoreUi", page)
        self.assertIn(b"details[data-mg-details]", page)
        self.assertIn(
            'if (typeof window.mgRestoreUi === "function") window.mgRestoreUi();',
            self.live_server.GOLD_COMMAND_CENTER_JS,
        )
        style_block = page.decode("utf-8").split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertNotIn("@import", style_block)
        self.assertNotIn("url(http", style_block)

    def test_wrapper_keeps_the_empty_string_contract(self) -> None:
        render = self.live_server.render_private_gold_intelligence_panel
        for value in (
            None,
            {},
            "not-a-dict",
            {"status": "NO_DATA"},
            {"status": "ERROR", "fair_value": {}},
        ):
            self.assertEqual(render(value), "")
        intel, _research = _fixture()
        rendered = render(intel)
        self.assertIn(ROOT_MARKER, rendered)
        self.assertNotIn('id="private-gold-research"', rendered)
        self.assertIn('data-horizon="15m"', rendered)

    def test_workspace_pill_names_the_reference_market(self) -> None:
        pills = self.live_server._render_workspace_gold_pills(self._state())
        self.assertIn("آب‌شده · کاغذ فردا: ۱۱۴,۸۵۰,۰۰۰ تومان", pills)
        self.assertNotIn("۱۱۴,۹۳۳,۰۰۰", pills)


class MeltedGoldViewHierarchyTests(unittest.TestCase):
    """Workstream A: live-first order, embedded strip and one collapsed study."""

    def _center(self, *, intel=None, bubble=None) -> str:
        live, research = _fixture()
        payload = copy.deepcopy(intel if intel is not None else live)
        return view.render_melted_gold_forecast_center(
            payload, research, bubble_research=bubble if bubble is not None else BUBBLE_DISPLAY
        )

    def test_live_sections_precede_both_research_sections(self) -> None:
        center = self._center()
        order = [
            'id="mg-now"',
            'id="mg-forecast"',
            'id="mg-drivers"',
            'id="mg-submarkets"',
            'id="mg-pulse"',
            'id="mg-trust"',
            'id="mg-bubble"',
            'id="private-gold-research"',
        ]
        positions = [center.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(
            center.index('<header class="mg-header">'), center.index('id="mg-now"')
        )

    def test_navigation_numbers_every_section_sequentially(self) -> None:
        center = self._center()
        nav = center[center.index('<nav class="mg-nav"') : center.index("</nav>")]
        self.assertNotIn(">عوامل تغییر حباب</a>", nav)
        links = re.findall(
            r'<a href="#([\w-]+)" data-mg-jump="[\w-]+"><b>([۰-۹]+)</b>', nav
        )
        self.assertEqual(
            links,
            [
                ("mg-now", "۱"),
                ("mg-forecast", "۲"),
                ("mg-drivers", "۳"),
                ("mg-submarkets", "۴"),
                ("mg-pulse", "۵"),
                ("mg-trust", "۶"),
                ("mg-bubble", "۷"),
                ("private-gold-research", "۸"),
            ],
        )
        numbered = re.findall(r'<span class="mg-step">([۰-۹]+)</span>', center)
        self.assertEqual(numbered, ["۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸"])

    def test_research_steps_compact_when_live_is_missing(self) -> None:
        _live, research = _fixture()
        center = view.render_melted_gold_forecast_center(
            None, research, bubble_research=BUBBLE_DISPLAY
        )
        self.assertEqual(re.findall(r'<span class="mg-step">([۰-۹]+)</span>', center), ["۱", "۲"])
        research_only = view.render_melted_gold_forecast_center(None, research)
        self.assertIn('<span class="mg-step">۱</span>', research_only)

    def test_observed_bubble_is_a_strip_inside_the_live_section(self) -> None:
        live, _research = _fixture()
        center = self._center(intel={**copy.deepcopy(live), "observed_bubble": OBSERVED_BUBBLE})
        self.assertIn('class="mg-observed-bubble-strip"', center)
        self.assertNotIn('<section id="mg-observed-bubble"', center)
        bind = center.index('id="mg-observed-bubble"')
        self.assertLess(center.index('id="mg-now"'), bind)
        self.assertLess(bind, center.index('id="mg-forecast"'))
        strip = center[bind:]
        for marker in (
            "حباب مشاهده‌شدهٔ کاغذ فردا",
            "پایان کندل ",
            "حباب نسبت به مرجع",
            "قیمت کاغذ فردا",
            "ارزش برابری · با هرات فردا",
            "سن اونس ",
            "سن هرات ",
        ):
            self.assertIn(marker, strip)

    def test_degraded_live_keeps_the_observed_section_before_the_notice(self) -> None:
        center = view.render_melted_gold_forecast_center(
            {"status": "NO_DATA", "observed_bubble": OBSERVED_BUBBLE}, None
        )
        self.assertIn('<section id="mg-observed-bubble" class="mg-section"', center)
        self.assertNotIn("mg-observed-bubble-strip", center)
        self.assertLess(
            center.index('id="mg-observed-bubble"'),
            center.index("پیش‌بینی زندهٔ آب‌شده در این لحظه"),
        )
        self.assertIn("ارزش برابری · با هرات فردا", center)

    def test_bubble_study_is_collapsed_and_still_carries_its_evidence(self) -> None:
        center = self._center()
        study = center[
            center.index('id="mg-bubble"') : center.index('id="private-gold-research"')
        ]
        self.assertIn('<details class="mg-details" data-mg-details="bubble-research">', study)
        self.assertNotIn('data-mg-details="bubble-research" open', study)
        for marker in (
            "پژوهش عوامل و گذار حباب آب‌شده",
            "عوامل تغییر حباب آب‌شده",
            "آفرهای کاغذ فردا و مظنه‌های مرجع اونس و هرات",
            "چه‌وقت حباب تغییر سمت می‌دهد؟",
            "کاهش خطا با افزودن عامل",
            "پژوهشی",
        ):
            self.assertIn(marker, study)

    def test_bubble_study_announces_the_herat_tomorrow_only_reference(self) -> None:
        center = self._center()
        study = center[
            center.index('id="mg-bubble"') : center.index('id="private-gold-research"')
        ]
        self.assertIn(
            "مرجع از آخرین مظنهٔ اونس و آخرین نرخ هرات فردایی به دست می‌آید.", study
        )
        self.assertNotIn("بزرگ‌ترِ آخرین نرخ‌های روز و فردای هرات", study)
        self.assertNotIn("هرات روز در", study)
        self.assertIn("ادامهٔ آخرین نرخ در ۶ کندل", study)

    def test_legacy_bubble_study_keeps_its_documented_reference(self) -> None:
        legacy = copy.deepcopy(BUBBLE_DISPLAY)
        legacy["reference_policy"] = "last_xau_max_last_herat_today_tomorrow"
        center = self._center(bubble=legacy)
        study = center[
            center.index('id="mg-bubble"') : center.index('id="private-gold-research"')
        ]
        self.assertIn("بزرگ‌ترِ آخرین نرخ‌های روز و فردای هرات", study)
        self.assertIn("هرات روز در ۶۰ کندل", study)
        self.assertNotIn("آخرین نرخ هرات فردایی", study)

    def test_share_thresholds_are_percentages_and_raw_bp_labels_never_render(self) -> None:
        center = self._center()
        self.assertNotIn("(bp)", center)
        self.assertIn("سهم آفر شنا(٪)", center)
        self.assertIn("۹۴٫۵٪", center)
        self.assertIn("تغییر هرات (واحد درصد)", center)
        self.assertIn("۰٫۲۴۰", center)

    def test_strip_and_section_styles_are_scoped_to_the_root(self) -> None:
        css = view.MELTED_GOLD_VIEW_CSS
        self.assertIn(".mg-observed-bubble-strip {", css)
        self.assertIn("border-top: 1px dashed var(--mg-line)", css)
        self.assertIn(".mg-observed-head {", css)
        self.assertIn("justify-content: space-between", css)
        self.assertIn("minmax(0, 1fr)", css)
        self.assertNotIn("@import", css)


OBSERVED_BUBBLE = {
    "reference_policy": BUBBLE_REFERENCE_POLICY,
    "origin_epoch": 1_800_000_000,
    "channel_price_toman": 114_850_000,
    "parity_toman": 114_760_000,
    "bubble_toman": 90_000,
    "bubble_bps": 7.84,
    "gold_usd": 4_000.0,
    "gold_age_seconds": 3_600,
    "herat_toman": 150_000,
    "herat_series": "HERAT_TOMORROW",
    "herat_age_seconds": 120,
}

BUBBLE_DISPLAY = {
    "as_of_utc": "2027-01-05T00:00:00+00:00",
    "direct_bars": 120,
    "price_bars": 480,
    "observed_policy": True,
    "reference_policy": BUBBLE_REFERENCE_POLICY,
    "today_bars": 60,
    "carried_bars": 6,
    "candidate_columns": 3_037,
    "neutral_band_bps": 10,
    "horizons": {
        "15m": {
            "factors": [
                {
                    "label": "حرکت دلار هرات",
                    "gain_added_to_controls_bps": 1.8,
                    "supported": False,
                    "primary_evidence": True,
                    "feature": "herat_ret_15m_bps",
                    "direction": "INCREASE",
                }
            ],
            "holdout_rows": 99,
            "windows": 22,
            "persistence_mae_bps": 6.4,
            "bubble_control_mae_bps": 5.9,
            "transitions": {
                "observed": {
                    "NEGATIVE": {
                        "rows": 40,
                        "windows": 10,
                        "positive": 0.1,
                        "negative": 0.9,
                        "rates": {"MORE_NEGATIVE": 0.6},
                        "median_change_bps": -12,
                        "change_p10_bps": -30,
                        "change_p90_bps": 10,
                    }
                }
            },
            "discovery": {
                "tested": 6,
                "full_brier": 0.21,
                "past_state_brier": 0.24,
                "patterns": [
                    {
                        "conditions": [
                            {"label": "سهم آفر شنا", "operator": ">", "threshold": 0.94458},
                            {"label": "تغییر هرات (bp)", "operator": "<=", "threshold": 24.0},
                        ],
                        "windows": 12,
                        "median_bps": 4,
                        "amount_supported": True,
                    }
                ],
            },
        }
    },
}


if __name__ == "__main__":
    unittest.main()
