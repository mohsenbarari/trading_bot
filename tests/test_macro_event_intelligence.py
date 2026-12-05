"""Stage 2B: macro event intelligence, two-step spotlight, dashboard wiring.

Every fixture here is synthetic.  No test touches the network: the refresh CLI's
HTTP layer is injected, and the dashboard is exercised through its pure render
functions.  ``/tmp`` is never used for fixtures; each test allocates (and
removes) a directory inside the repository.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hmac
from http import HTTPStatus
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = REPO_ROOT / "apps" / "coin_rate_estimator"
for _candidate in (
    str(REPO_ROOT),
    "/usr/lib/python3/dist-packages",
    "/usr/local/lib/python3/dist-packages",
):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import jdatetime  # noqa: E402

from core.market_intelligence import macro_event_intelligence as macro  # noqa: E402
from core.market_intelligence import private_pipeline_contracts as contracts  # noqa: E402
from core.market_intelligence.coin_rate_engine import (  # noqa: E402
    COIN_RATE_ENGINE_VERSION,
)
from core.market_intelligence.private_pipeline_contracts import (  # noqa: E402
    ESTIMATOR_RATE_GRID_V1,
    EstimatorSnapshotV2,
    content_hash,
)
from scripts import refresh_macro_event_intelligence as refresh_script  # noqa: E402


# Friday 2026-12-04 15:30 Tehran.
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
XAU_USD = 4057.0
MELTED_TOMAN = 50_105_000


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _event(
    country: str,
    title: str,
    offset_hours: float,
    *,
    importance: str = "HIGH",
    actual: object = None,
    forecast: object = None,
    previous: object = None,
    unit: str = "",
) -> dict:
    return {
        "country": country,
        "title": title,
        "date": _iso(NOW + timedelta(hours=offset_hours)),
        "importance": importance,
        "actual": actual,
        "forecast": forecast,
        "previous": previous,
        "unit": unit,
    }


def _jobs_calendar() -> list[dict]:
    """The synthetic Dec 1-4 US calendar used by the evidence scorer test."""

    return [
        _event("US", "ADP Employment Change", -48, importance="MEDIUM",
               actual="76K", forecast="80K", previous="78K"),
        _event("US", "ISM Services Employment", -24, importance="MEDIUM",
               actual=48.9, forecast=51.4, previous=51.4),
        _event("US", "ISM Services Prices", -24, importance="MEDIUM",
               actual=58.2, forecast=56.0, previous=57.0),
        _event("US", "Challenger Job Cuts", -24, importance="MEDIUM",
               actual="75.3K", forecast="—", previous="44.0K"),
        _event("US", "Continuing Jobless Claims", -24, importance="MEDIUM",
               actual="1730K", forecast="1720K", previous="1710K"),
        _event("US", "Initial Jobless Claims", -24, importance="MEDIUM",
               actual="181K", forecast="195K", previous="190K"),
        _event("US", "Non Farm Payrolls", 6, forecast="90K", previous="165K"),
        _event("US", "Unemployment Rate", 6, forecast="4.1", previous="4.1", unit="%"),
    ]


def _load_live_server() -> object:
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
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


def _primary_snapshot_document(now: datetime, *, version: int = 7) -> dict:
    document = {
        "contract": "estimator_snapshot/2.0",
        "snapshot_version": version,
        "generated_at_utc": _iso(now),
        "input_snapshot_hash": content_hash([]),
        "model_version": COIN_RATE_ENGINE_VERSION,
        "feed_mode": "PRIVATE_PRIMARY",
        "status": "OK",
        "rates": [
            {
                "instrument": instrument,
                "settlement": settlement,
                "status": "ESTIMATED",
                "value": "17500",
                "unit": "PROJECT_THOUSAND_TOMAN",
                "lower_bound": "17000",
                "upper_bound": "18000",
                "confidence": "HIGH",
                "method": "TEST_PRIMARY",
                "reason_code": None,
                "underlying_source": "MELTED_GOLD_PRIVATE",
                "underlying_age_seconds": 30,
                "anchor_age_seconds": 30,
                "market_regime": "RANGE",
            }
            for instrument, settlement in ESTIMATOR_RATE_GRID_V1
        ],
        "health": [],
        "inputs": [],
        "reason_codes": [],
    }
    from unittest import mock

    with mock.patch.object(
        contracts, "estimator_snapshot_id", lambda value: "0" * 64
    ):
        draft = EstimatorSnapshotV2.model_validate(
            {**document, "snapshot_id": "0" * 64}
        )
    payload = draft.model_dump(mode="json")
    payload["snapshot_id"] = contracts.estimator_snapshot_id(draft)
    return EstimatorSnapshotV2.model_validate(payload).model_dump(mode="json")


class _WorkspaceTempDir(unittest.TestCase):
    """Fixture directory inside the repo; always removed, never under ``/tmp``."""

    def setUp(self) -> None:
        self._root = Path(tempfile.mkdtemp(prefix=".macro-intel-test-", dir=str(REPO_ROOT)))

    def tearDown(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)


class HistoricalImpactProfileTests(unittest.TestCase):
    """Empirical matrix, archetype matching, and 3-scenario pricing."""

    def test_schema_and_region_vocabulary_are_exact(self) -> None:
        self.assertEqual(
            macro.MACRO_INTELLIGENCE_SCHEMA,
            "private_gold_macro_event_intelligence/v1",
        )
        self.assertEqual(
            macro.MACRO_SIDECAR_FILENAME, "latest-macro-event-intelligence.json"
        )
        self.assertEqual(macro.HISTORICAL_CANDLE_COUNT, 34_401)
        expected = {
            "US": ("آمریکا", "USD"),
            "EU": ("اروپا", "EUR"),
            "DE": ("آلمان / اروپا", "EUR"),
            "CN": ("چین", "CNY"),
            "JP": ("ژاپن", "JPY"),
            "GB": ("بریتانیا", "GBP"),
            "SG": ("سنگاپور", "SGD"),
            "CH": ("سوئیس", "CHF"),
            "CA": ("کانادا", "CAD"),
            "AU": ("استرالیا", "AUD"),
            "GLOBAL": ("جهانی / اوپک", "USD"),
            "IR": ("ایران", "IRT"),
        }
        for code, (label, currency) in expected.items():
            self.assertEqual(macro.REGION_META[code]["label_fa"], label)
            self.assertEqual(macro.REGION_META[code]["currency"], currency)
        for alias, target in (
            ("USD", "US"),
            ("EUR", "EU"),
            ("GBP", "GB"),
            ("JPY", "JP"),
            ("CNY", "CN"),
            ("SGD", "SG"),
        ):
            self.assertEqual(macro.resolve_country_code(alias), target)

    def test_archetype_lookup_table(self) -> None:
        cases = {
            ("US", "Non Farm Payrolls"): "US_NFP",
            ("US", "Non-Farm Employment Change"): "US_NFP",
            ("US", "Unemployment Rate"): "US_UNRATE",
            ("US", "Average Hourly Earnings"): "US_AHE",
            ("US", "Inflation Rate"): "US_CPI",
            ("US", "Core PCE Price Index"): "US_PCE",
            ("US", "Interest Rate"): "US_FOMC",
            ("US", "ISM Manufacturing PMI"): "US_ISM_MFG",
            ("US", "ISM Services PMI"): "US_ISM_SVC",
            ("US", "JOLTs Job Openings"): "US_JOLTS",
            ("US", "PPI"): "US_PPI",
            ("US", "Retail Sales"): "US_RETAIL",
            ("US", "Michigan Consumer Sentiment"): "US_SENTIMENT",
            ("EU", "ECB Interest Rate"): "EU_ECB",
            ("EU", "Inflation Rate"): "EU_CPI",
            ("DE", "Inflation Rate"): "EU_CPI",
            ("GB", "Interest Rate"): "GB_BOE",
            ("GB", "GDP"): "GB_MACRO",
            ("JP", "Interest Rate"): "JP_BOJ",
            ("JP", "Tankan"): "JP_MACRO",
            ("CN", "PMI"): "CN_PMI",
            ("CN", "Balance of Trade"): "CN_TRADE",
            ("SG", "CPI"): "SG_MACRO",
            ("IR", "حراج شمش طلا"): "IR_GOLD_COIN_AUCTION",
            ("IR", "عرضه ارز بانک مرکزی"): "IR_CBI_FX_SUPPLY",
        }
        for (country, title), expected in cases.items():
            self.assertEqual(
                macro.match_event_archetype(country, title),
                expected,
                f"{country}/{title}",
            )
        self.assertIsNone(macro.match_event_archetype("US", "ADP Employment Change"))

    def test_persian_title_translation_covers_the_calendar(self) -> None:
        titles = (
            "Unemployment Rate",
            "Non Farm Payrolls",
            "Average Hourly Earnings",
            "Retail Sales",
            "Inflation Rate",
            "Interest Rate",
            "Consumer Confidence",
            "Manufacturing PMI",
            "Services PMI",
            "Balance of Trade",
            "Exports",
            "Imports",
            "Michigan Consumer Sentiment",
            "Employment Change",
            "GDP",
        )
        for title in titles:
            translated = macro.translate_event_title_to_fa(title)
            self.assertTrue(translated.strip(), title)
            without_codes = re.sub(r"\([^)]*\)", "", translated)
            self.assertFalse(
                any("a" <= character.lower() <= "z" for character in without_codes),
                f"{title} -> {translated}",
            )
        translated_period = macro.translate_event_title_to_fa("Retail Sales m/m")
        self.assertTrue(translated_period.startswith("خرده‌فروشی"))
        self.assertIn("ماهانه", translated_period)

    def test_jalali_timestamps_match_the_reference_calendar(self) -> None:
        for moment in (
            datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
            datetime(2023, 1, 1, 0, 0, tzinfo=timezone.utc),
            datetime(2025, 3, 21, 9, 30, tzinfo=timezone.utc),
        ):
            fields = macro.tehran_datetime_fields(moment)
            local = moment.astimezone(timezone(timedelta(hours=3, minutes=30)))
            reference = jdatetime.date.fromgregorian(
                date=datetime(local.year, local.month, local.day)
            )
            self.assertEqual(
                fields["fa_date"],
                macro.to_persian_digits(
                    f"{reference.year:04d}/{reference.month:02d}/{reference.day:02d}"
                ),
            )


    def test_calendar_document_always_covers_singapore(self) -> None:
        events = macro.normalize_calendar_events(
            [
                _event("US", "Non Farm Payrolls", 6, forecast="90K", previous="165K"),
                _event(
                    "SG", "Retail Sales", 3, importance="LOW",
                    forecast="1.0%", previous="0.9%",
                ),
            ],
            now=NOW,
        )
        document = macro.build_calendar_document(events, now=NOW)
        self.assertIn("سنگاپور", document["region_labels_fa"])
        self.assertIn("آمریکا", document["region_labels_fa"])
        self.assertLessEqual(document["row_count"], macro.CALENDAR_DISPLAY_MAX_ROWS)

    def test_scenarios_carry_correct_economic_signs(self) -> None:
        def build(code: str) -> dict:
            return macro.build_step1_historical(
                code, xau_usd=3645.0, melted_toman=114_200_000
            )

        nfp = build("US_NFP")
        scenarios = {item["code"]: item for item in nfp["scenarios"]}
        self.assertEqual(len(nfp["scenarios"]), 3)
        self.assertEqual(nfp["releases_analyzed"], 37)
        self.assertEqual(nfp["candles_analyzed"], 34_401)
        self.assertGreater(scenarios["BULLISH_GOLD"]["expected_xau_bps"], 0)
        self.assertLess(scenarios["BEARISH_GOLD"]["expected_xau_bps"], 0)
        self.assertEqual(scenarios["INLINE"]["expected_xau_bps"], 0.0)
        for scenario in nfp["scenarios"]:
            self.assertAlmostEqual(
                scenario["expected_xau_usd_delta"],
                3645.0 * scenario["expected_xau_bps"] / 10_000.0,
                places=2,
            )
            self.assertEqual(
                scenario["expected_melted_toman_delta"],
                int(round(114_200_000 * scenario["expected_xau_bps"] / 10_000.0)),
            )
        columns = nfp["scenario_columns"]
        self.assertEqual(
            [column["label_fa"] for column in columns],
            ["بالاتر از پیش‌بینی", "مطابق انتظار", "پایین‌تر از پیش‌بینی"],
        )
        self.assertEqual(columns[0]["scenario_code"], "BEARISH_GOLD")
        self.assertEqual(columns[2]["scenario_code"], "BULLISH_GOLD")

        unrate = {item["code"]: item for item in build("US_UNRATE")["scenarios"]}
        self.assertGreater(unrate["BULLISH_GOLD"]["expected_xau_bps"], 0)
        self.assertLess(unrate["BEARISH_GOLD"]["expected_xau_bps"], 0)

        cpi = {item["code"]: item for item in build("US_CPI")["scenarios"]}
        self.assertLess(cpi["BEARISH_GOLD"]["expected_xau_bps"], 0)
        self.assertGreater(cpi["BULLISH_GOLD"]["expected_xau_bps"], 0)

        fomc = {item["code"]: item for item in build("US_FOMC")["scenarios"]}
        self.assertAlmostEqual(fomc["BEARISH_GOLD"]["expected_xau_bps"], -48.0)
        self.assertAlmostEqual(fomc["BULLISH_GOLD"]["expected_xau_bps"], 52.0)

        for code in ("EU_ECB", "GB_BOE", "JP_BOJ", "CN_PMI", "SG_MACRO"):
            candidates = {item["code"]: item for item in build(code)["scenarios"]}
            self.assertGreater(
                candidates["BULLISH_GOLD"]["expected_xau_bps"], 0, code
            )
            self.assertLess(
                candidates["BEARISH_GOLD"]["expected_xau_bps"], 0, code
            )

        auction = build("IR_GOLD_COIN_AUCTION")
        self.assertEqual(auction["gold_polarity"], "DOMESTIC_BASIS_DAMPENER")
        for scenario in auction["scenarios"]:
            self.assertEqual(scenario["expected_xau_bps"], 0.0)
            self.assertEqual(scenario["expected_xau_usd_delta"], 0.0)
            self.assertLessEqual(scenario["expected_melted_basis_bps"], 0.0)
        self.assertLess(auction["scenarios"][2]["expected_melted_toman_delta"], 0)
        self.assertEqual(auction["scenarios"][2]["expected_coin_bubble_bps"], -110.0)

        fx_supply = build("IR_CBI_FX_SUPPLY")
        self.assertEqual(fx_supply["gold_polarity"], "DOMESTIC_FX_DAMPENER")
        self.assertLess(fx_supply["scenarios"][2]["expected_melted_toman_delta"], 0)

    def test_reference_prices_drive_usd_and_toman_deltas(self) -> None:
        cheap = macro.build_step1_historical(
            "US_NFP", xau_usd=4000.0, melted_toman=120_000_000
        )
        scenario = {item["code"]: item for item in cheap["scenarios"]}["BEARISH_GOLD"]
        self.assertEqual(cheap["xau_usd_reference"], 4000.0)
        self.assertEqual(cheap["melted_toman_reference"], 120_000_000)
        self.assertEqual(
            scenario["expected_melted_toman_delta"],
            int(round(120_000_000 * scenario["expected_xau_bps"] / 10_000.0)),
        )
        with self.assertRaises(ValueError):
            macro.build_step1_historical("NOT_A_REAL_EVENT")

    def test_historical_summary_matches_the_empirical_study(self) -> None:
        step = macro.build_step1_historical("US_NFP")
        summary = step["summary_fa"]
        self.assertIn("۳۷", summary)
        self.assertIn("۱۲۹", summary)
        self.assertIn("۴۷", summary)
        self.assertIn("دلار", summary)
        self.assertIn("میلیون تومان", summary)
        self.assertIn("دوره انتشار ماهانه", summary)
        domestic = macro.build_step1_historical("IR_GOLD_COIN_AUCTION")
        self.assertIn("اثر ندارد", domestic["summary_fa"])



class TwoStepSpotlightEvidenceTests(unittest.TestCase):
    """The flagship analyzer must emit both steps with accurate vote counts."""

    def setUp(self) -> None:
        self.spotlights = macro.analyze_spotlight_events(
            _jobs_calendar(),
            now=NOW,
            xau_usd=XAU_USD,
            melted_toman=MELTED_TOMAN,
            domestic_events=macro.build_iran_domestic_events(NOW),
        )

    def _jobs(self) -> dict:
        return next(item for item in self.spotlights if item["group"] == "US_JOBS")

    def test_selection_prioritizes_us_jobs_and_iran_domestic(self) -> None:
        groups = [item["group"] for item in self.spotlights]
        self.assertIn("US_JOBS", groups)
        self.assertIn("IR_DOMESTIC", groups)
        self.assertLessEqual(len(self.spotlights), 3)
        epochs = [item["event_epoch"] for item in self.spotlights]
        self.assertEqual(epochs, sorted(epochs))
        jobs = self._jobs()
        self.assertEqual(jobs["country"], "US")
        self.assertEqual(jobs["region_label_fa"], "آمریکا")
        self.assertIn("NFP", jobs["title_fa"])
        self.assertTrue(jobs["fa_datetime"])
        self.assertEqual(jobs["forecast_text"], "۹۰K")
        self.assertEqual(jobs["previous_text"], "۱۶۵K")
        self.assertEqual(len(jobs["companion_indicators"]), 1)
        self.assertIn("بیکاری", jobs["companion_indicators"][0]["title_fa"])
        self.assertEqual(jobs["companion_indicators"][0]["forecast_text"], "۴.۱%")

    def test_both_steps_are_populated_with_labor_evidence(self) -> None:
        jobs = self._jobs()
        step1 = jobs["step1_historical"]
        step2 = jobs["step2_evidence"]
        self.assertIn("۳۷", step1["summary_fa"])
        self.assertIn("۱۲۹", step1["summary_fa"])
        self.assertEqual(len(step1["scenarios"]), 3)
        self.assertEqual(len(step1["scenario_columns"]), 3)
        indicators = [item["indicator_fa"] for item in step2["evidence_items"]]
        for expected in (
            "اشتغال بخش خصوصی ADP",
            "اشتغال بخش خدمات ISM",
            "تعدیل نیرو (Challenger)",
            "ادعاهای مستمر بیکاری",
            "ادعاهای اولیه بیکاری",
            "اجماع بازار برای NFP",
        ):
            self.assertIn(expected, indicators)
        self.assertEqual(len(indicators), len(set(indicators)))
        self.assertEqual(step2["bullish_votes"], 5)
        self.assertEqual(step2["bearish_votes"], 1)
        self.assertEqual(step2["net_gold_bias"], "BULLISH_XAU")
        self.assertIn("صعودی", step2["conclusion_fa"])
        notes = " ".join(item["note_fa"] for item in step2["evidence_items"])
        self.assertIn("زیر ۵۰", notes)
        self.assertIn("ADP کمتر از پیش‌بینی", notes)
        self.assertIn("افت شدید", notes)
        self.assertIn("مستمر بیکاری بالاتر از پیش‌بینی", notes)
        self.assertIn("اولیه بیکاری هفتگی (مقاومت", notes)
        adp = next(
            item for item in step2["evidence_items"] if "ADP" in item["indicator_fa"]
        )
        self.assertEqual(adp["actual_text"], "۷۶K")
        self.assertIn("۸۰K", adp["reference_text"])
        signal_values = {
            item["gold_signal"]
            for item in step2["evidence_items"]
            if item["gold_signal"] != "NEUTRAL"
        }
        self.assertEqual(signal_values, {"BULLISH_GOLD", "BEARISH_GOLD"})

    def test_cpi_family_scores_its_leading_inflation_evidence(self) -> None:
        events = _jobs_calendar() + [
            _event(
                "US", "PPI", -30, importance="MEDIUM",
                actual="0.4%", forecast="0.2%", previous="0.1%",
            ),
            _event(
                "US", "UoM Inflation Expectations", -20, importance="MEDIUM",
                actual="3.4%", forecast="3.2%", previous="3.1%",
            ),
            _event(
                "US", "Inflation Rate", 24,
                forecast="3.1", previous="3.2", unit="%",
            ),
        ]
        spotlights = macro.analyze_spotlight_events(
            events, now=NOW, xau_usd=XAU_USD, melted_toman=MELTED_TOMAN
        )
        cpi = next(item for item in spotlights if item["group"] == "US_CPI")
        indicators = [
            item["indicator_fa"]
            for item in cpi["step2_evidence"]["evidence_items"]
        ]
        self.assertIn("تورم تولیدکننده (PPI)", indicators)
        self.assertIn("انتظارات تورمی میشیگان", indicators)
        self.assertEqual(cpi["step2_evidence"]["bearish_votes"], 2)
        self.assertEqual(cpi["step2_evidence"]["bullish_votes"], 0)
        self.assertEqual(cpi["net_gold_bias"], "BEARISH_XAU")
        self.assertLess(
            cpi["step1_historical"]["scenarios"][2]["expected_xau_bps"], 0.0
        )

    def test_domestic_spotlight_uses_market_context_and_news(self) -> None:
        news = macro.parse_news_feed(
            """<?xml version="1.0"?><rss><channel>
            <item><title>حراج سکه بانک مرکزی فردا - ایرنا</title>
            <pubDate>Fri, 04 Dec 2026 08:00:00 GMT</pubDate></item>
            </channel></rss>""",
            source="Google News فارسی",
            now=NOW,
        )
        spotlights = macro.analyze_spotlight_events(
            _jobs_calendar(),
            now=NOW,
            xau_usd=XAU_USD,
            melted_toman=MELTED_TOMAN,
            domestic_events=macro.build_iran_domestic_events(NOW, news_items=news),
            news_items=news,
            market_context={
                "usdt_herat_spread_bps": 320.0,
                "coin_imam_bubble_bps": 3_500.0,
            },
        )
        iran = next(item for item in spotlights if item["group"] == "IR_DOMESTIC")
        self.assertEqual(iran["net_gold_bias"], "DOMESTIC_DAMPENER")
        self.assertEqual(iran["gold_polarity"], "DOMESTIC_BASIS_DAMPENER")
        self.assertEqual(iran["step1_historical"]["scenarios"][0]["expected_xau_bps"], 0.0)
        notes = " ".join(
            item["note_fa"] for item in iran["step2_evidence"]["evidence_items"]
        )
        self.assertIn("تخلیه", notes)
        self.assertIn("حباب", notes)
        self.assertEqual(
            iran["bias_label_fa"],
            macro.NET_GOLD_BIAS_LABELS_FA["DOMESTIC_DAMPENER"],
        )
        self.assertIn("کاهنده حباب", iran["step2_evidence"]["conclusion_fa"])



RSS_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Google News</title>
<item>
  <title>حراج سکه بانک مرکزی فردا برگزار می‌شود - ایرنا</title>
  <link>https://example.test/auction</link>
  <pubDate>Fri, 04 Dec 2026 08:00:00 GMT</pubDate>
  <source url="https://www.irna.ir">ایرنا</source>
</item>
<item>
  <title>Gold hits record high as Fed rate cut bets rise - Reuters</title>
  <link>https://example.test/gold</link>
  <pubDate>Fri, 04 Dec 2026 09:30:00 GMT</pubDate>
</item>
</channel></rss>"""


EQUITY_RSS_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Google News</title>
<item>
  <title>Wall Street plunges as VIX spikes above 22 - Reuters</title>
  <link>https://example.test/us-stocks</link>
  <pubDate>Fri, 04 Dec 2026 09:00:00 GMT</pubDate>
  <source url="https://www.reuters.com">Reuters</source>
</item>
<item>
  <title>China stocks slide as Shanghai and Hang Seng fall - SCMP</title>
  <link>https://example.test/cn-stocks</link>
  <pubDate>Fri, 04 Dec 2026 09:10:00 GMT</pubDate>
  <source url="https://www.scmp.com">SCMP</source>
</item>
<item>
  <title>DAX and FTSE slip as European stocks drop - FT</title>
  <link>https://example.test/eu-stocks</link>
  <pubDate>Fri, 04 Dec 2026 09:20:00 GMT</pubDate>
  <source url="https://www.ft.com">FT</source>
</item>
<item>
  <title>Gold hits record high as Fed rate cut bets rise - Reuters</title>
  <link>https://example.test/gold</link>
  <pubDate>Fri, 04 Dec 2026 09:30:00 GMT</pubDate>
  <source url="https://www.reuters.com">Reuters</source>
</item>
</channel></rss>"""


def _tradingview_payload() -> str:
    return json.dumps(
        {
            "status": "ok",
            "result": [
                {
                    "country": "US",
                    "title": "Non Farm Payrolls",
                    "date": "2026-12-04T18:00:00.000Z",
                    "importance": 1,
                    "forecast": "90K",
                    "previous": "165K",
                },
                {
                    "country": "SG",
                    "title": "CPI",
                    "date": "2026-12-04T20:00:00.000Z",
                    "importance": 0,
                    "forecast": "2.0%",
                    "previous": "2.1%",
                },
            ],
        }
    )


def _faireconomy_payload() -> str:
    return json.dumps(
        [
            {
                "country": "US",
                "title": "Non Farm Payrolls",
                "date": "2026-12-04T18:00:00.000Z",
                "impact": "High",
                "forecast": "90K",
                "previous": "165K",
                "actual": "88K",
            }
        ]
    )


def _scanner_row(
    symbol: str,
    price: float,
    change_pct: float,
    *,
    change_abs: float | None = None,
    perf_week: float | None = None,
    perf_month: float | None = None,
    high: float | None = None,
    low: float | None = None,
) -> dict:
    """One TradingView scanner row in the exact ``{"s": ..., "d": [...]}`` shape."""

    return {
        "s": symbol,
        "d": [
            symbol.split(":")[-1],
            f"{symbol} feed description",
            price,
            change_pct,
            change_abs,
            perf_week,
            perf_month,
            high,
            low,
        ],
    }


GLOBAL_SCANNER_ROWS: tuple[dict, ...] = (
    _scanner_row("SP:SPX", 6849.25, 1.10, change_abs=74.5, perf_week=0.9,
                 perf_month=2.4, high=6900.0, low=6800.0),
    _scanner_row("NASDAQ:NDX", 25480.5, 1.35, change_abs=339.2, perf_week=1.4,
                 perf_month=3.1, high=25520.0, low=25210.0),
    _scanner_row("DJ:DJI", 47250.0, 0.62, change_abs=291.0, perf_week=0.4,
                 perf_month=1.2, high=47310.0, low=47020.0),
    _scanner_row("CBOE:VIX", 21.4, 6.35, change_abs=1.28, perf_week=-3.2,
                 perf_month=4.1, high=21.9, low=19.4),
    _scanner_row("SSE:000001", 3830.4, -1.20, change_abs=-46.5, perf_week=-2.1,
                 perf_month=-3.4, high=3890.0, low=3820.0),
    _scanner_row("HSI:HSI", 25640.0, -0.95, change_abs=-246.0, perf_week=-1.8,
                 perf_month=-2.6, high=25940.0, low=25580.0),
    _scanner_row("AMEX:FXI", 45.2, -1.05, change_abs=-0.48, perf_week=-1.9,
                 perf_month=-2.2, high=45.9, low=45.0),
    _scanner_row("TVC:NI225", 50210.0, -2.70, change_abs=-1393.0, perf_week=-3.4,
                 perf_month=-4.8, high=51400.0, low=50100.0),
    _scanner_row("KRX:KOSPI", 3980.0, -1.80, change_abs=-73.0, perf_week=-2.7,
                 perf_month=-3.1, high=4040.0, low=3970.0),
    _scanner_row("TVC:SX5E", 5580.0, -0.85, change_abs=-47.9, perf_week=-1.1,
                 perf_month=-0.6, high=5620.0, low=5570.0),
    _scanner_row("XETR:DAX", 24150.0, -0.60, change_abs=-145.8, perf_week=-0.9,
                 perf_month=0.4, high=24320.0, low=24110.0),
    _scanner_row("FTSE:UKX", 9720.0, -0.42, change_abs=-41.0, perf_week=-0.7,
                 perf_month=0.2, high=9770.0, low=9700.0),
    _scanner_row("TVC:STI", 4210.5, -0.30, change_abs=-12.7, perf_week=-0.4,
                 perf_month=0.3, high=4225.0, low=4202.0),
    _scanner_row("OANDA:XAUUSD", 4057.0, 0.35, change_abs=14.2, perf_week=2.4,
                 perf_month=5.1, high=4072.0, low=4030.0),
    _scanner_row("TVC:DXY", 99.45, 0.50, change_abs=0.49, perf_week=0.8,
                 perf_month=1.1, high=99.6, low=98.9),
    _scanner_row("TVC:US10Y", 4.250, 0.60, change_abs=0.025, perf_week=1.4,
                 perf_month=2.0, high=4.27, low=4.21),
    _scanner_row("TVC:US02Y", 3.780, 0.30, change_abs=0.011, perf_week=0.9,
                 perf_month=1.5, high=3.80, low=3.76),
    _scanner_row("NYMEX:CL1!", 62.4, 1.80, change_abs=1.10, perf_week=2.9,
                 perf_month=-1.4, high=62.9, low=61.2),
)


def _scanner_payload() -> str:
    return json.dumps(
        {"totalCount": len(GLOBAL_SCANNER_ROWS), "data": list(GLOBAL_SCANNER_ROWS)}
    )


def _ok_fetch(url: str, timeout: float) -> str:
    if "scanner.tradingview.com" in url:
        return _scanner_payload()
    if "tradingview" in url:
        return _tradingview_payload()
    if "faireconomy" in url:
        return _faireconomy_payload()
    return RSS_SAMPLE


def _offline_fetch(url: str, timeout: float) -> str:
    raise OSError("network unreachable")


class IranDomesticNewsAndRefreshTests(_WorkspaceTempDir):
    """Recurring auctions, RSS parsing, custom events, fail-open CLI."""

    def test_recurring_auction_schedule_matches_tehran_sessions(self) -> None:
        schedule = macro.build_iran_domestic_schedule(NOW)
        self.assertTrue(schedule)
        weekdays: set[str] = set()
        for event in schedule:
            start = datetime.fromisoformat(
                str(event["event_time_utc"]).replace("Z", "+00:00")
            )
            local = start.astimezone(macro.TEHRAN_TZ)
            self.assertIn(local.weekday(), (6, 1))
            self.assertEqual((local.hour, local.minute), (12, 0))
            self.assertEqual(event["country"], "IR")
            self.assertEqual(event["region_label_fa"], "ایران")
            self.assertEqual(event["currency"], "IRT")
            self.assertEqual(event["archetype"], "IR_GOLD_COIN_AUCTION")
            self.assertEqual(event["gold_polarity"], "DOMESTIC_BASIS_DAMPENER")
            self.assertEqual(event["importance"], "HIGH")
            self.assertEqual(event["kind"], "RECURRING_AUCTION")
            end = datetime.fromisoformat(
                str(event["event_end_utc"]).replace("Z", "+00:00")
            )
            self.assertEqual(int((end - start).total_seconds()), 4 * 3600)
            weekdays.add(event["fa_weekday"])
        self.assertEqual(weekdays, {"یکشنبه", "سه‌شنبه"})

    def test_rss_parser_cleans_titles_and_classifies_topics(self) -> None:
        items = macro.parse_news_feed(RSS_SAMPLE, source="Google News", now=NOW)
        self.assertEqual(len(items), 2)
        auction, gold = items
        self.assertEqual(auction["title"], "حراج سکه بانک مرکزی فردا برگزار می‌شود")
        self.assertEqual(auction["source"], "ایرنا")
        self.assertEqual(auction["topic_fa"], "حراج طلا و سکه ایران")
        self.assertEqual(auction["impact_code"], "DAMPENING")
        self.assertEqual(auction["impact_fa"], "فشار کاهنده حباب")
        self.assertEqual(gold["title"], "Gold hits record high as Fed rate cut bets rise")
        self.assertEqual(gold["topic_fa"], "اونس جهانی و بانک‌های مرکزی")
        self.assertEqual(gold["impact_code"], "SUPPORTIVE")
        self.assertTrue(auction["published_fa"].startswith("۱۴۰۵/۰۹/۱۳"))
        self.assertEqual(macro.parse_news_feed("<rss><channel>", now=NOW), [])
        self.assertEqual(macro.parse_news_feed("", now=NOW), [])
        digest = macro.build_news_digest(items, limit=8)
        self.assertEqual(len(digest), 2)
        self.assertEqual(digest[0]["title"], gold["title"])


    def test_custom_events_and_news_anchors_merge(self) -> None:
        path = self._root / macro.MACRO_CUSTOM_IRAN_EVENTS_FILENAME
        path.write_text(
            json.dumps(
                {
                    "events": [
                        {
                            "title_fa": "حراج ویژه شمش طلا",
                            "event_time_utc": _iso(NOW + timedelta(hours=30)),
                            "note_fa": "ثبت اپراتور",
                        },
                        {
                            "title_fa": "عرضه ارز ویژه بانک مرکزی",
                            "event_time_utc": _iso(NOW + timedelta(hours=10)),
                        },
                        {"title_fa": "بدون زمان"},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        custom = macro.load_custom_iran_events(path)
        self.assertEqual(len(custom), 2)
        by_title = {event["title_fa"]: event for event in custom}
        self.assertEqual(by_title["حراج ویژه شمش طلا"]["source"], "custom")
        self.assertEqual(
            by_title["عرضه ارز ویژه بانک مرکزی"]["archetype"], "IR_CBI_FX_SUPPLY"
        )
        self.assertEqual(
            by_title["حراج ویژه شمش طلا"]["archetype"], "IR_GOLD_COIN_AUCTION"
        )
        self.assertEqual(macro.load_custom_iran_events(self._root / "absent.json"), [])
        news = macro.parse_news_feed(RSS_SAMPLE, now=NOW)
        merged = macro.build_iran_domestic_events(
            NOW, news_items=news, custom_events=custom
        )
        sources = {event["source"] for event in merged}
        self.assertIn("custom", sources)
        self.assertIn("recurring", sources)
        self.assertTrue(any(event["kind"] == "NEWS_ANCHOR" for event in merged))
        epochs = [event["event_epoch"] for event in merged]
        self.assertEqual(epochs, sorted(epochs))

    def test_refresh_writes_mode_644_and_preserves_cache_on_failure(self) -> None:
        output = self._root / "snap" / macro.MACRO_SIDECAR_FILENAME
        document = refresh_script.refresh(
            output_path=output,
            gold_sidecar_path=None,
            custom_iran_events=None,
            now=NOW,
            fetch_text=_ok_fetch,
        )
        self.assertEqual(document["status"], "OK")
        self.assertTrue(output.is_file())
        self.assertEqual(output.stat().st_mode & 0o777, 0o644)
        self.assertEqual(document["sources"]["tradingview"], "ok")
        self.assertEqual(document["sources"]["faireconomy"], "ok")
        nfp = next(
            event
            for event in document["calendar"]["events"]
            if event["archetype"] == "US_NFP"
        )
        self.assertEqual(nfp["actual_text"], "۸۸K")
        self.assertEqual(
            nfp["title_fa"], "تغییرات اشتغال بخش غیرکشاورزی آمریکا (NFP)"
        )
        self.assertTrue(document["news"]["digest"])

        payload = json.loads(output.read_text(encoding="utf-8"))
        for event in payload["calendar"]["events"]:
            event["title"] = "CACHED-MARKER"
        output.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        cached = refresh_script.refresh(
            output_path=output,
            gold_sidecar_path=None,
            custom_iran_events=None,
            now=NOW,
            fetch_text=_offline_fetch,
        )
        self.assertTrue(
            any(
                event["title"] == "CACHED-MARKER"
                for event in cached["calendar"]["events"]
            )
        )
        self.assertIn("کش‌شده", str(cached["fetch_warning"]))
        self.assertTrue(cached["sources"]["cache_used"])
        self.assertEqual(cached["sources"]["tradingview"], "error")
        self.assertEqual(output.stat().st_mode & 0o777, 0o644)

    def test_cli_flags_have_the_documented_defaults(self) -> None:
        defaults = refresh_script.build_parser().parse_args([])
        self.assertEqual(defaults.output_path, refresh_script.DEFAULT_OUTPUT_PATH)
        self.assertEqual(
            defaults.gold_sidecar_path, refresh_script.DEFAULT_GOLD_SIDECAR_PATH
        )
        self.assertEqual(
            defaults.custom_iran_events, refresh_script.DEFAULT_CUSTOM_IRAN_EVENTS
        )
        self.assertEqual(defaults.timeout, 10.0)
        self.assertTrue(
            refresh_script.DEFAULT_OUTPUT_PATH.endswith(
                "snapshots/latest-macro-event-intelligence.json"
            )
        )

    def test_gold_sidecar_context_feeds_live_prices(self) -> None:
        gold_path = self._root / "latest-private-gold-intelligence.json"
        gold_path.write_text(
            json.dumps(
                {
                    "fair_value": {
                        "xau_eff_usd": 4100.5,
                        "channel_price_toman": 51_500_000,
                        "usdt_herat_spread_bps": 310.0,
                        "coin_imam_bubble_bps": 3_400.0,
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        context = refresh_script.load_gold_context(gold_path)
        self.assertEqual(context["xau_eff_usd"], 4100.5)
        self.assertEqual(context["channel_price_toman"], 51_500_000)
        document = refresh_script.refresh(
            output_path=self._root / "snap" / macro.MACRO_SIDECAR_FILENAME,
            gold_sidecar_path=gold_path,
            custom_iran_events=None,
            now=NOW,
            fetch_text=_ok_fetch,
        )
        market = document["market_context"]
        self.assertEqual(market["xau_eff_usd"], 4100.5)
        self.assertEqual(market["melted_toman"], 51_500_000)
        nfp = next(
            event
            for event in document["spotlight_events"]
            if event["group"] == "US_JOBS"
        )
        bullish = nfp["step1_historical"]["scenarios"][0]
        self.assertAlmostEqual(
            bullish["expected_xau_usd_delta"],
            4100.5 * bullish["expected_xau_bps"] / 10_000.0,
            places=2,
        )



def _gold_intelligence_document(*, generated_at: datetime) -> dict:
    drivers = [
        {
            "label_fa": "شکاف تتر به دلار هرات",
            "impact_bps": 3.4,
            "impact_toman": 39_000,
            "direction": "UP",
        },
        {
            "label_fa": "بازده ۱ساعته اونس جهانی",
            "impact_bps": -2.1,
            "impact_toman": -24_000,
            "direction": "DOWN",
        },
    ]
    horizons = {}
    for horizon, label, tier in (
        ("15m", "۱۵ دقیقه", "HIGH"),
        ("2h", "۲ ساعت", "HIGH"),
        ("1d", "روزانه (۲۴ ساعت)", "MEDIUM"),
        ("7d", "هفتگی (۷ روز)", "EXPERIMENTAL_7D"),
    ):
        horizons[horizon] = {
            "label_fa": label,
            "pred_basis_change_bps": 1.2,
            "pred_price_return_bps": 5.0,
            "pred_target_price_toman": 50_100_000,
            "direction": "UP",
            "confidence_tier": tier,
            "top_drivers": [dict(driver) for driver in drivers],
        }
    return {
        "schema_version": "private_gold_live_intelligence/v1",
        "status": "OK",
        "generated_at_utc": _iso(generated_at),
        "bar_age_seconds": 60,
        "fair_value": {
            "channel_price_toman": 50_105_000,
            "parity_price_toman": 50_258_627,
            "observed_basis_bps": -30.61,
            "observed_basis_toman": -153_627,
            "nowcast_fair_price_toman": 50_234_710,
            "mispricing_vs_nowcast_bps": -25.85,
            "mispricing_vs_nowcast_toman": -129_710,
            "top_drivers": drivers,
        },
        "syndicate_pulse": {
            "adaptive_pulse_2d_15m_bps": 2.25,
            "adaptive_pulse_7d_15m_bps": 1.75,
            "adaptive_pulse_7d_2h_bps": 1.1,
            "adaptive_regime_churn_2d_vs_21d": 4.2,
            "unexplained_channel_ignition_15m_bps": 0.4,
            "alert_level": "BULLISH_PULSE",
            "label_fa": "پالس خرید فعال در کانال",
        },
        "horizons": horizons,
        "calibration": {
            "status": "CALIBRATED",
            "label_fa": "کالیبره و پایدار",
            "horizons": {
                "15m": {
                    "label_fa": "۱۵ دقیقه",
                    "matured_samples": 24,
                    "live_mae_bps": 12.5,
                    "applied_bias_bps": 1.2,
                },
                "2h": {
                    "label_fa": "۲ ساعت",
                    "matured_samples": 18,
                    "live_mae_bps": 9.4,
                    "applied_bias_bps": -0.6,
                },
                "1d": {
                    "label_fa": "روزانه (۲۴ ساعت)",
                    "matured_samples": 6,
                    "live_mae_bps": 22.1,
                    "applied_bias_bps": 2.1,
                },
            },
        },
        "submarket_fair_values": {},
    }



def _macro_document(*, global_markets: object = ()) -> dict:
    events = [
        _event("US", "Non Farm Payrolls", 6, forecast="90K", previous="165K"),
        _event("US", "Inflation Rate", 30, forecast="3.1%", previous="3.2%"),
        _event("EU", "ECB Interest Rate", 14, forecast="3.5%", previous="3.5%"),
        _event(
            "DE", "Inflation Rate", 18, importance="MEDIUM",
            forecast="2.1%", previous="2.2%",
        ),
        _event("CN", "PMI", 2, forecast="50.2", previous="49.8"),
        _event("JP", "BoJ Interest Rate", 34, forecast="0.5%", previous="0.5%"),
        _event("GB", "Interest Rate", 26, forecast="4.0%", previous="4.0%"),
        _event(
            "SG", "CPI", 8, importance="MEDIUM",
            forecast="2.0%", previous="2.1%",
        ),
    ]
    news = macro.parse_news_feed(RSS_SAMPLE, now=NOW)
    return macro.build_macro_event_intelligence(
        events=events,
        news_items=news,
        global_markets=global_markets,
        now=NOW,
        gold_context={
            "xau_eff_usd": XAU_USD,
            "channel_price_toman": MELTED_TOMAN,
            "usdt_herat_spread_bps": 310.0,
            "coin_imam_bubble_bps": 3_400.0,
        },
    )


def _equity_macro_document() -> dict:
    """Macro document whose digest covers every equity news category."""

    return macro.build_macro_event_intelligence(
        events=[
            _event("US", "Non Farm Payrolls", 6, forecast="90K", previous="165K"),
            _event("CN", "PMI", 2, forecast="50.2", previous="49.8"),
            _event("DE", "Inflation Rate", 18, importance="MEDIUM",
                   forecast="2.1%", previous="2.2%"),
            _event("IR", "Tehran Gold Auction", 5, forecast="—", previous="—"),
        ],
        news_items=macro.parse_news_feed(EQUITY_RSS_SAMPLE, now=NOW),
        global_markets=GLOBAL_SCANNER_ROWS,
        now=NOW,
        gold_context={
            "xau_eff_usd": XAU_USD,
            "channel_price_toman": MELTED_TOMAN,
            "usdt_herat_spread_bps": 310.0,
            "coin_imam_bubble_bps": 3_400.0,
        },
    )


class DashboardMacroRenderingTests(_WorkspaceTempDir):
    """Sidecar loading, calibration bar, driver chips, and the macro panel."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def setUp(self) -> None:
        super().setUp()
        self._snapshot_path = self._root / "latest-estimator-snapshot.json"
        self._gold_sidecar_path = (
            self._root / "latest-private-gold-intelligence.json"
        )
        self._macro_sidecar_path = self._root / macro.MACRO_SIDECAR_FILENAME
        self._snapshot_path.write_text(
            json.dumps({"snapshot": _primary_snapshot_document(NOW)}),
            encoding="utf-8",
        )

    def _write_sidecars(self, *, macro_document: object = None) -> None:
        self._gold_sidecar_path.write_text(
            json.dumps(
                _gold_intelligence_document(generated_at=NOW), ensure_ascii=False
            ),
            encoding="utf-8",
        )
        document = _macro_document() if macro_document is None else macro_document
        self._macro_sidecar_path.write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )

    def _overlay(self, *, now: datetime | None = None) -> dict:
        return self.live_server.overlay_primary_snapshot_rates(
            {"settlements": {}},
            snapshot_path=self._snapshot_path,
            now_utc=now or NOW,
        )

    def test_valid_macro_sidecar_is_attached_and_bad_ones_fail_open(self) -> None:
        self._write_sidecars()
        projected = self._overlay()
        self.assertIn("macro_event_intelligence", projected)
        self.assertIn("private_gold_intelligence", projected)
        attached = projected["macro_event_intelligence"]
        self.assertEqual(attached["schema_version"], macro.MACRO_INTELLIGENCE_SCHEMA)
        self.assertEqual(attached["status"], "OK")

        stale = _macro_document()
        stale["generated_at_utc"] = _iso(NOW - timedelta(seconds=7201))
        self._write_sidecars(macro_document=stale)
        self.assertNotIn("macro_event_intelligence", self._overlay())

        future = _macro_document()
        future["generated_at_utc"] = _iso(NOW + timedelta(seconds=30))
        self._write_sidecars(macro_document=future)
        self.assertNotIn("macro_event_intelligence", self._overlay())

        foreign = _macro_document()
        foreign["schema_version"] = "private_gold_macro_event_intelligence/v0"
        self._write_sidecars(macro_document=foreign)
        self.assertNotIn("macro_event_intelligence", self._overlay())

        self._macro_sidecar_path.write_text("{not-json", encoding="utf-8")
        self.assertNotIn("macro_event_intelligence", self._overlay())

        self._macro_sidecar_path.unlink()
        self.assertNotIn("macro_event_intelligence", self._overlay())


    def test_gold_center_renders_calibration_and_driver_impacts(self) -> None:
        self._write_sidecars()
        projected = self._overlay()
        panel = self.live_server.render_private_gold_intelligence_panel(
            projected["private_gold_intelligence"]
        )
        self.assertIn('id="melted-gold-center"', panel)
        self.assertIn("پیش‌بینی قیمت آب‌شده · کاغذ فردا", panel)
        self.assertIn("خودتنظیمی مدل: کالیبره و پایدار", panel)
        self.assertIn("mg-chip-ok", panel)
        self.assertIn("آخرین قیمت کانال · کاغذ فردا", panel)
        self.assertIn("۵۰,۱۰۵,۰۰۰", panel)
        self.assertIn("۵۰,۲۳۵,۰۰۰", panel)
        self.assertIn("پایین‌تر از ارزش منصفانه است", panel)
        for label in (
            "۱۵ دقیقهٔ آینده",
            "۲ ساعت آینده",
            "۲۴ ساعت آینده",
            "۷ روز آینده",
        ):
            self.assertIn(label, panel)
        # Section 6 replaces the retired calibration chips, in Toman.
        self.assertIn("اعتبار مدل", panel)
        self.assertIn("<td>۲۴</td>", panel)
        self.assertIn("<td>۱۸</td>", panel)
        self.assertIn("<td>۶</td>", panel)
        self.assertIn("≈ ۶۳,۰۰۰ تومان", panel)
        self.assertIn("+۶,۰۰۰", panel)
        self.assertNotIn("کالیبراسیون آنلاین خودکار", panel)
        self.assertNotIn(" bps", panel)
        # Driver impacts carry the Toman value and the tone classes.
        self.assertIn("شکاف تتر به دلار هرات", panel)
        self.assertIn("+۳۹,۰۰۰", panel)
        self.assertIn("-۲۴,۰۰۰", panel)
        self.assertIn("mg-drv-up", panel)
        self.assertIn("mg-drv-down", panel)
        self.assertIn("minmax(230px, 1fr)", self.live_server.render_page(
            projected, estimate_fragment=False
        ).decode("utf-8"))

    def test_macro_panel_renders_both_steps_calendar_and_news(self) -> None:
        self._write_sidecars()
        projected = self._overlay()
        self.assertIn("macro_event_intelligence", projected)
        panel = self.live_server.render_macro_event_intelligence_panel(
            projected["macro_event_intelligence"]
        )
        self.assertIn("هوش رویدادهای کلان، سیاسی و اقتصادی جهان و ایران", panel)
        self.assertIn(
            "تحلیل ویژه رویدادهای حساس پیشِ‌رو (دوگانه سنوات گذشته + شواهد پیش‌نگر)",
            panel,
        )
        self.assertIn("گام ۱ — اثر تاریخی بر اونس و آبشده (سنوات گذشته)", panel)
        self.assertIn("گام ۲ — پیش‌بینی آمار طبق شواهد منتشرشده و برآیند اثر", panel)
        self.assertIn("بالاتر از پیش‌بینی", panel)
        self.assertIn("مطابق انتظار", panel)
        self.assertIn("پایین‌تر از پیش‌بینی", panel)
        self.assertIn("دلار اونس", panel)
        self.assertIn("تومان آبشده", panel)
        self.assertIn("شواهد حامی اونس", panel)
        self.assertIn("تقویم رویدادهای مهم اقتصادی جهان و ایران", panel)
        for label in (
            "آمریکا",
            "اروپا",
            "چین",
            "ژاپن",
            "بریتانیا",
            "سنگاپور",
            "ایران",
        ):
            self.assertIn(label, panel)
        for header in (
            "زمان (تهران)",
            "منطقه",
            "رویداد",
            "اهمیت",
            "قبلی",
            "پیش‌بینی",
            "اعلام‌شده",
            "اثر بر طلا / آبشده",
        ):
            self.assertIn(header, panel)
        self.assertIn(
            "رصد زنده اخبار سیاسی و اقتصادی مؤثر بر طلا و ارز (جهان و ایران)",
            panel,
        )
        self.assertIn("حمایتی / صعودی", panel)
        self.assertIn("فشار کاهنده حباب", panel)

        page = self.live_server.render_page(projected, estimate_fragment=False)
        self.assertIn(b"class=\"surface-panel macro-intel-panel\"", page)
        fragment = self.live_server.render_page(projected, estimate_fragment=True)
        self.assertIn(b"macro-intel-panel", fragment)
        self.assertIn("هوش رویدادهای کلان".encode("utf-8"), fragment)

    def test_macro_panel_escapes_every_dynamic_string(self) -> None:
        payload = "<script>alert('xss')</script>"
        document = _macro_document()
        document["spotlight_events"][0]["title_fa"] = payload
        document["spotlight_events"][0]["step1_historical"]["summary_fa"] = payload
        document["spotlight_events"][0]["step2_evidence"]["conclusion_fa"] = payload
        document["calendar"]["rows"][0]["title_fa"] = payload
        document["news"]["digest"][0]["title"] = payload
        document["fetch_warning"] = payload
        self._write_sidecars(macro_document=document)
        projected = self._overlay()
        panel = self.live_server.render_macro_event_intelligence_panel(
            projected["macro_event_intelligence"]
        )
        self.assertNotIn("<script>", panel)
        self.assertIn("&lt;script&gt;", panel)

    def test_macro_panel_renders_nothing_without_ok_status(self) -> None:
        render = self.live_server.render_macro_event_intelligence_panel
        self.assertEqual(render(None), "")
        self.assertEqual(render("not-a-dict"), "")
        self.assertEqual(render({}), "")
        self.assertEqual(render({"status": "DEGRADED"}), "")
        self.assertEqual(
            render({"status": "OK", "spotlight_events": [], "calendar": {}, "news": {}}),
            "",
        )
        page = self.live_server.render_page(
            {"settlements": {}, "macro_event_intelligence": {"status": "DEGRADED"}},
            estimate_fragment=False,
        )
        self.assertNotIn(b'class="surface-panel macro-intel-panel"', page)

    # ------------------------------------------------------------------
    # Stage 4B: unified workspace tab, global markets, interactive filters
    # ------------------------------------------------------------------

    def _render_home(self, projected: dict) -> str:
        return self.live_server.render_page(
            projected,
            page="home",
            home_path="/estimate",
            gold_intel_path="/estimate/gold-intelligence",
        ).decode("utf-8")

    def test_home_renders_two_workspace_tabs_without_gold_clutter_in_tab_one(self) -> None:
        self._write_sidecars(macro_document=_equity_macro_document())
        projected = self._overlay()
        page = self._render_home(projected)

        self.assertIn("تخمین لحظه‌ای سکه", page)
        self.assertIn("اتاق فرمان پیش‌بینی آب‌شده، اونس جهانی و بورس‌های دنیا", page)
        self.assertIn('class="workspace-tabs"', page)
        self.assertIn('data-workspace-tab="coins"', page)
        self.assertIn('data-workspace-tab="gold-intel"', page)
        self.assertIn('href="/estimate"', page)
        self.assertIn('href="/estimate/gold-intelligence"', page)

        coins_open = page.split('id="workspace-panel-coins"')[1].split(">")[0]
        self.assertNotIn("hidden", coins_open)
        gold_open = page.split('id="workspace-panel-gold-intel"')[1].split(">")[0]
        self.assertIn("hidden", gold_open)

        tab_one = page.split('<div id="estimate-content">')[1].split(
            '<div class="side-column">'
        )[0]
        self.assertIn("table-section", tab_one)
        for marker in ("mg-root", "macro-intel-panel", "global-markets-panel"):
            self.assertNotIn(marker, tab_one)

        self.assertIn(
            '<div id="gold-intel-content"><div class="gold-command-center"', page
        )
        command_center = page.split('<div id="gold-intel-content">')[1]
        self.assertIn("mg-root", command_center)
        self.assertIn("macro-intel-panel", command_center)
        self.assertIn("global-markets-panel", command_center)

        # Tab 2 carries the live channel price and ounce summary pills.
        self.assertIn("workspace-tab-pills", page)
        self.assertIn("۵۰,۱۰۵,۰۰۰", page)
        self.assertIn("۴,۰۵۷.۰۰", page)

        fragment = self.live_server.render_page(
            projected, estimate_fragment=True
        ).decode("utf-8")
        self.assertIn('<div id="table-fragment">', fragment)
        fragment_table = fragment.split('<div id="table-fragment">')[1].split(
            '<div id="gold-intel-fragment">'
        )[0]
        for marker in ("mg-root", "macro-intel-panel", "global-markets-panel"):
            self.assertNotIn(marker, fragment_table)
        gold_fragment = fragment.split('<div id="gold-intel-fragment">')[1]
        self.assertIn("gold-command-center", gold_fragment)
        self.assertIn("mg-root", gold_fragment)
        self.assertIn("macro-intel-panel", gold_fragment)
        self.assertIn("global-markets-panel", gold_fragment)

    def test_direct_gold_intelligence_route_activates_the_second_tab(self) -> None:
        self._write_sidecars(macro_document=_equity_macro_document())
        projected = self._overlay()
        page = self.live_server.render_page(
            projected,
            page="gold_intelligence",
            home_path="/estimate",
            gold_intel_path="/estimate/gold-intelligence",
        ).decode("utf-8")

        coins_open = page.split('id="workspace-panel-coins"')[1].split(">")[0]
        self.assertIn("hidden", coins_open)
        gold_open = page.split('id="workspace-panel-gold-intel"')[1].split(">")[0]
        self.assertNotIn("hidden", gold_open)
        self.assertIn('data-workspace-tab="gold-intel"', page)
        self.assertIn('href="/estimate/gold-intelligence"', page)

    def test_gold_intelligence_route_is_wired_into_the_dashboard_handler(self) -> None:
        scope = _dashboard_handler_scope()
        handler = scope["handler_factory"](
            "/estimate",
            scope["StateStore"](),
            market_db=Path("/synthetic-market"),
            conversation_db=Path("/synthetic-conversation"),
            calibration_db=Path("/synthetic-calibration"),
            feedback_db=Path("/synthetic-feedback"),
            calibration_corpus_db=Path("/synthetic-corpus"),
            coin_group_staging_db=None,
            write_token=None,
            refresh_estimate=mock.Mock(),
            group_live_control=mock.Mock(),
        )

        instance = handler.__new__(handler)
        instance.path = "/estimate/gold-intelligence"
        instance.headers = scope["Message"]()
        instance.rfile = scope["BytesIO"]()
        instance.wfile = scope["BytesIO"]()
        instance.connection = mock.Mock()
        instance.close_connection = False
        instance._headers = mock.Mock()
        instance._get_session_token = lambda: "synthetic-token"

        instance.do_GET()

        render_page = scope["render_page"]
        self.assertEqual(instance._headers.call_args.args[0], HTTPStatus.OK)
        self.assertEqual(instance.wfile.getvalue(), b"synthetic gold intelligence")
        self.assertEqual(render_page.call_args.kwargs["page"], "gold_intelligence")
        self.assertEqual(
            render_page.call_args.kwargs["gold_intel_path"],
            "/estimate/gold-intelligence",
        )
        self.assertEqual(render_page.call_args.kwargs["home_path"], "/estimate")

        instance.path = "/estimate"
        instance.wfile = scope["BytesIO"]()
        instance.do_GET()
        self.assertEqual(render_page.call_args.kwargs.get("page", "home"), "home")

    def test_global_market_terminal_lists_every_index_and_the_regime(self) -> None:
        self._write_sidecars(macro_document=_equity_macro_document())
        projected = self._overlay()
        panel = self.live_server.render_global_markets_panel(
            projected["macro_event_intelligence"]
        )
        self.assertIn('class="surface-panel global-markets-panel"', panel)
        for label in (
            "S&amp;P 500",
            "Nasdaq 100",
            "VIX",
            "Shanghai SSE",
            "Hang Seng",
            "Nikkei 225",
            "DAX",
            "FTSE 100",
            "DXY",
            "US 10Y",
        ):
            self.assertIn(label, panel)
        for group_label in (
            "بورس آمریکا و وال‌استریت",
            "بورس چین و هنگ‌کنگ",
            "بورس‌های آسیا، اروپا و بریتانیا",
            "اونس و محرک‌های بین‌بازاری",
        ):
            self.assertIn(group_label, panel)
        self.assertIn("global-markets-grid", panel)
        self.assertIn("global-regime-banner", panel)
        self.assertIn(macro.GLOBAL_REGIME_LABELS_FA["SAFE_HAVEN_RISK_OFF"], panel)
        self.assertIn("محرک‌های حامی اونس: ۸", panel)
        self.assertIn("محرک‌های فشاری بر اونس: ۴", panel)
        regime_summary = projected["macro_event_intelligence"]["global_markets"][
            "regime"
        ]["executive_summary_fa"]
        self.assertIn(regime_summary, panel)
        self.assertIn("حامی اونس", panel)
        self.assertIn("فشار بر اونس", panel)
        self.assertIn("اثر علّی بر طلا", panel)

        page = self._render_home(projected)
        self.assertIn("global-markets-panel", page)
        self.assertIn("دماسنج بورس‌های جهان", page)
        self.assertIn("اونس جهانی و فشار دلار/اوراق", page)
        self.assertIn("رویداد کلیدی پیش‌رو", page)
        self.assertNotIn("چشم‌انداز ۴ افق آب‌شده", page)
        self.assertNotIn("ارزش منصفانه آب‌شده", page)
        self.assertNotIn("پالس کانال و رویداد کلیدی", page)

    def test_news_and_calendar_filters_render_pills_and_causal_analysis(self) -> None:
        self._write_sidecars(macro_document=_equity_macro_document())
        projected = self._overlay()
        panel = self.live_server.render_macro_event_intelligence_panel(
            projected["macro_event_intelligence"]
        )
        for pill in (
            "همه اخبار",
            "بورس آمریکا",
            "بورس چین و آسیا",
            "بورس اروپا و جهان",
            "اونس و اقتصاد کلان",
            "طلا و ارز ایران",
            "سیاسی و ژئوپلیتیک",
        ):
            self.assertIn(pill, panel)
        for code in (
            "US_STOCKS",
            "CN_ASIA_STOCKS",
            "EU_GLOBAL_STOCKS",
            "OUNCE_MACRO",
        ):
            self.assertIn(f'data-news-filter="{code}"', panel)
        self.assertIn('data-news-category="US_STOCKS"', panel)
        self.assertIn('data-news-category="CN_ASIA_STOCKS"', panel)
        self.assertIn('data-news-category="EU_GLOBAL_STOCKS"', panel)
        self.assertIn("تحلیل اثر:", panel)
        self.assertIn("macro-news-analysis", panel)

        for region_pill in (
            "همه مناطق",
            "آمریکا",
            "چین",
            "اروپا و بریتانیا",
            "ژاپن و سنگاپور",
            "ایران",
        ):
            self.assertIn(region_pill, panel)
        for code in ("ALL", "US", "CN", "EU_GB", "ASIA", "IR"):
            self.assertIn(f'data-cal-filter="{code}"', panel)
        self.assertIn('data-cal-country="US"', panel)
        self.assertIn('data-cal-country="DE"', panel)
        self.assertIn('data-cal-country="CN"', panel)
        self.assertIn('data-intel-zone="spotlight"', panel)
        self.assertIn('data-intel-zone="news-calendar"', panel)
        self.assertIn("macro-intel-hub", panel)
        self.assertIn("data-intel-zone-scope", panel)

    def test_gold_command_center_escapes_global_markets_and_news_analysis(self) -> None:
        payload = "<script>alert('xss')</script>"
        document = _equity_macro_document()
        markets = document["global_markets"]
        markets["groups"][0]["label_fa"] = payload
        markets["groups"][0]["regional_summary_fa"] = payload
        markets["regime"]["executive_summary_fa"] = payload
        markets["regime"]["regime_label_fa"] = payload
        markets["quotes"][0]["name_fa"] = payload
        markets["quotes"][0]["gold_transmission_fa"] = payload
        markets["quotes"][0]["price_text"] = payload
        document["news"]["digest"][0]["analysis_fa"] = payload
        document["news"]["digest"][0]["category_code"] = payload
        self._write_sidecars(macro_document=document)
        projected = self._overlay()
        command_center = self.live_server.render_unified_gold_command_center(projected)
        panel = self.live_server.render_global_markets_panel(
            projected["macro_event_intelligence"]
        )
        for chunk in (command_center, panel):
            self.assertNotIn("<script>", chunk)
            self.assertIn("&lt;script&gt;", chunk)
        page = self._render_home(projected)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;", page)


def _dashboard_handler_scope() -> dict:
    """Execute the real handler factory with synthetic dependencies only."""

    import ast
    from email.message import Message
    from http.server import BaseHTTPRequestHandler
    import inspect
    import io

    source_path = REPO_ROOT / "apps" / "coin_rate_estimator" / "live_server.py"
    source = source_path.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    starts = [
        index
        for index, line in enumerate(lines)
        if line.startswith("def handler_factory(")
    ]
    if len(starts) != 1:
        raise AssertionError("exactly one dashboard handler factory is required")
    block = "".join(inspect.getblock(lines[starts[0]:]))
    tree = ast.parse(block, str(source_path), feature_version=(3, 11))
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise AssertionError("handler factory must stay a single function")
    factory = tree.body[0]
    ast.increment_lineno(factory, starts[0])
    module = ast.fix_missing_locations(
        ast.Module(
            body=[
                ast.ImportFrom(
                    module="__future__",
                    names=[ast.alias(name="annotations")],
                    level=0,
                ),
                factory,
            ],
            type_ignores=[],
        )
    )
    namespace = {
        "BaseHTTPRequestHandler": BaseHTTPRequestHandler,
        "HTTPStatus": HTTPStatus,
        "Path": Path,
        "RUNTIME_ROOT": Path("/synthetic-dashboard-only"),
        "SessionStore": mock.Mock(),
        "StateStore": mock.Mock(),
        "ConditionReviewService": mock.Mock(),
        "DEFAULT_CONDITION_OWNER_PACK": Path("/synthetic-owner"),
        "DEFAULT_CONDITION_MODEL": Path("/synthetic-model"),
        "_env_bounded_int": lambda _name, default, **_kwargs: default,
        "urlsplit": urlsplit,
        "parse_qs": parse_qs,
        "re": re,
        "time": time,
        "hmac": hmac,
        "json": json,
        "sqlite3": mock.Mock(),
        "ConditionReviewError": RuntimeError,
        "render_page": mock.Mock(return_value=b"synthetic gold intelligence"),
        "render_login_page": mock.Mock(return_value=b"synthetic login"),
        "health_response": mock.Mock(return_value=(HTTPStatus.OK, {})),
        "Message": Message,
        "BytesIO": io.BytesIO,
    }
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace


# ---------------------------------------------------------------------------
# Stage 4A: global stock markets, cross-asset ounce regime, analytical news
# ---------------------------------------------------------------------------


class GlobalMarketCatalogTests(unittest.TestCase):
    """The four groups and all eighteen canonical tickers are published."""

    def test_catalog_matches_the_stage4a_specification(self) -> None:
        self.assertEqual(
            [group["code"] for group in macro.GLOBAL_MARKET_GROUPS],
            ["US_EQUITIES", "CHINA_EQUITIES", "GLOBAL_EQUITIES", "OUNCE_CROSS_ASSETS"],
        )
        self.assertEqual(
            [group["label_fa"] for group in macro.GLOBAL_MARKET_GROUPS],
            [
                "بورس آمریکا و وال‌استریت",
                "بورس چین و هنگ‌کنگ",
                "بورس‌های آسیا، اروپا و بریتانیا",
                "اونس و محرک‌های بین‌بازاری",
            ],
        )
        self.assertEqual(len(macro.GLOBAL_MARKET_SYMBOLS), 18)
        self.assertEqual(
            macro.GLOBAL_MARKET_SYMBOLS,
            (
                "SP:SPX",
                "NASDAQ:NDX",
                "DJ:DJI",
                "CBOE:VIX",
                "SSE:000001",
                "HSI:HSI",
                "AMEX:FXI",
                "TVC:NI225",
                "KRX:KOSPI",
                "TVC:SX5E",
                "XETR:DAX",
                "FTSE:UKX",
                "TVC:STI",
                "OANDA:XAUUSD",
                "TVC:DXY",
                "TVC:US10Y",
                "TVC:US02Y",
                "NYMEX:CL1!",
            ),
        )
        self.assertEqual(
            macro.GLOBAL_MARKET_ALIASES,
            {
                "TVC:VIX": "CBOE:VIX",
                "TVC:UKX": "FTSE:UKX",
                "SGX:STI": "TVC:STI",
                "TVC:GOLD": "OANDA:XAUUSD",
                "TVC:USOIL": "NYMEX:CL1!",
            },
        )
        self.assertEqual(macro.GLOBAL_MARKET_SPECS["TVC:STI"]["region_fa"], "سنگاپور")
        self.assertEqual(
            macro.GLOBAL_MARKET_SPECS["OANDA:XAUUSD"]["group"], "OUNCE_CROSS_ASSETS"
        )
        self.assertEqual(macro.GLOBAL_MARKET_SPECS["CBOE:VIX"]["kind"], "VOLATILITY")

    def test_all_eighteen_symbols_normalize_from_scanner_rows(self) -> None:
        quotes = macro.normalize_global_market_quotes(GLOBAL_SCANNER_ROWS)
        self.assertEqual(len(quotes), 18)
        self.assertEqual(
            [quote["symbol"] for quote in quotes], list(macro.GLOBAL_MARKET_SYMBOLS)
        )
        for quote in quotes:
            spec = macro.GLOBAL_MARKET_SPECS[quote["symbol"]]
            with self.subTest(symbol=quote["symbol"]):
                self.assertEqual(quote["group"], spec["group"])
                self.assertEqual(quote["kind"], spec["kind"])
                self.assertEqual(quote["name_fa"], spec["name_fa"])
                self.assertEqual(quote["short_fa"], spec["short_fa"])
                self.assertEqual(quote["region_fa"], spec["region_fa"])
                self.assertIsInstance(quote["price"], float)
                self.assertIsInstance(quote["change_pct_1d"], float)
                self.assertIn(
                    quote["gold_signal"],
                    {"BULLISH_GOLD", "BEARISH_GOLD", "NEUTRAL"},
                )
                self.assertEqual(
                    quote["signal_label_fa"],
                    macro.GOLD_SIGNAL_LABELS_FA[quote["gold_signal"]],
                )
                self.assertTrue(quote["gold_transmission_fa"])
                self.assertIn(quote["direction"], {"UP", "DOWN", "FLAT"})


    def test_persian_price_and_change_text_use_smart_decimals(self) -> None:
        by_symbol = {
            quote["symbol"]: quote
            for quote in macro.normalize_global_market_quotes(GLOBAL_SCANNER_ROWS)
        }
        self.assertEqual(by_symbol["SP:SPX"]["price_text"], "۶,۸۴۹")
        self.assertEqual(by_symbol["SP:SPX"]["change_pct_text"], "+۱.۱۰%")
        self.assertEqual(by_symbol["OANDA:XAUUSD"]["price_text"], "۴,۰۵۷.۰۰")
        self.assertEqual(by_symbol["TVC:DXY"]["price_text"], "۹۹.۴۵")
        self.assertEqual(by_symbol["TVC:US10Y"]["price_text"], "۴.۲۵۰%")
        self.assertEqual(by_symbol["TVC:US02Y"]["price_text"], "۳.۷۸۰%")
        self.assertEqual(by_symbol["CBOE:VIX"]["price_text"], "۲۱.۴۰")
        self.assertEqual(by_symbol["SSE:000001"]["change_pct_text"], "-۱.۲۰%")
        self.assertEqual(by_symbol["TVC:NI225"]["perf_week_text"], "-۳.۴۰%")
        self.assertEqual(by_symbol["SP:SPX"]["perf_month_text"], "+۲.۴۰%")

    def test_alias_rows_map_onto_the_canonical_ticker(self) -> None:
        alias_rows = [
            _scanner_row("TVC:VIX", 18.2, -1.5),
            _scanner_row("TVC:UKX", 9720.0, -0.42),
            _scanner_row("SGX:STI", 4210.5, -0.30),
            _scanner_row("TVC:GOLD", 4057.0, 0.35),
            _scanner_row("TVC:USOIL", 62.4, 1.80),
        ]
        quotes = macro.normalize_global_market_quotes(alias_rows)
        self.assertEqual(
            [quote["symbol"] for quote in quotes],
            ["CBOE:VIX", "FTSE:UKX", "TVC:STI", "OANDA:XAUUSD", "NYMEX:CL1!"],
        )
        self.assertEqual(macro.resolve_global_market_symbol("tvc:gold"), "OANDA:XAUUSD")
        self.assertIsNone(macro.resolve_global_market_symbol("BINANCE:BTCUSDT"))
        self.assertIsNone(macro.resolve_global_market_symbol(None))

    def test_cached_normalized_quotes_round_trip_unchanged(self) -> None:
        first = macro.normalize_global_market_quotes(GLOBAL_SCANNER_ROWS)
        second = macro.normalize_global_market_quotes(first)
        self.assertEqual(first, second)

    def test_empty_feed_keeps_the_board_shape_and_reports_no_data(self) -> None:
        board = macro.build_global_markets_intelligence([])
        self.assertEqual(board["status"], "NO_DATA")
        self.assertEqual(board["quote_count"], 0)
        self.assertEqual(
            [group["code"] for group in board["groups"]],
            [group["code"] for group in macro.GLOBAL_MARKET_GROUPS],
        )
        self.assertTrue(all(group["regional_summary_fa"] for group in board["groups"]))
        self.assertEqual(board["regime"]["regime_code"], "BALANCED_CONSOLIDATION")
        self.assertIn("دسترس نیست", board["regime"]["executive_summary_fa"])


class GlobalMarketRegimeTests(unittest.TestCase):
    """Cross-asset transmissions must carry the correct economic sign."""

    def test_transmission_polarity_for_every_asset_class(self) -> None:
        cases = (
            ("VOLATILITY", 22.4, 1.0, "BULLISH_GOLD"),
            ("VOLATILITY", 12.0, -5.0, "BEARISH_GOLD"),
            ("DOLLAR", 99.5, 0.5, "BEARISH_GOLD"),
            ("DOLLAR", 98.2, -0.4, "BULLISH_GOLD"),
            ("YIELD", 4.25, 0.6, "BEARISH_GOLD"),
            ("YIELD", 4.10, -0.7, "BULLISH_GOLD"),
            ("US_EQUITY", 6849.0, 1.1, "BEARISH_GOLD"),
            ("US_EQUITY", 6700.0, -1.2, "BULLISH_GOLD"),
            ("CHINA_EQUITY", 3830.0, -1.2, "BULLISH_GOLD"),
            ("CHINA_EQUITY", 3900.0, 1.5, "BULLISH_GOLD"),
            ("GLOBAL_EQUITY", 50210.0, -2.7, "BULLISH_GOLD"),
            ("GLOBAL_EQUITY", 51000.0, 1.4, "BEARISH_GOLD"),
            ("OIL", 62.4, 1.8, "BULLISH_GOLD"),
            ("OIL", 61.0, -1.9, "BEARISH_GOLD"),
            ("GOLD", 4057.0, 0.3, "BULLISH_GOLD"),
            ("GOLD", 4057.0, -0.4, "BEARISH_GOLD"),
            ("GOLD", 4057.0, 0.0, "NEUTRAL"),
        )
        for kind, price, change, expected in cases:
            with self.subTest(kind=kind, change=change):
                result = macro.global_market_gold_transmission(kind, price, change)
                self.assertEqual(result["gold_signal"], expected)
                self.assertEqual(
                    result["signal_label_fa"],
                    macro.GOLD_SIGNAL_LABELS_FA[expected],
                )
                self.assertTrue(result["gold_transmission_fa"])

    def test_board_signals_and_regime_match_the_fixture(self) -> None:
        board = macro.build_global_markets_intelligence(
            GLOBAL_SCANNER_ROWS, xau_usd=XAU_USD, melted_toman=MELTED_TOMAN
        )
        self.assertEqual(board["status"], "OK")
        self.assertEqual(board["quote_count"], 18)
        self.assertEqual(
            [(group["code"], group["item_count"]) for group in board["groups"]],
            [
                ("US_EQUITIES", 4),
                ("CHINA_EQUITIES", 3),
                ("GLOBAL_EQUITIES", 6),
                ("OUNCE_CROSS_ASSETS", 5),
            ],
        )
        signals = {
            quote["symbol"]: quote["gold_signal"] for quote in board["quotes"]
        }
        self.assertEqual(signals["CBOE:VIX"], "BULLISH_GOLD")
        self.assertEqual(signals["TVC:DXY"], "BEARISH_GOLD")
        self.assertEqual(signals["SSE:000001"], "BULLISH_GOLD")
        self.assertEqual(signals["TVC:NI225"], "BULLISH_GOLD")
        self.assertEqual(signals["SP:SPX"], "BEARISH_GOLD")
        self.assertEqual(signals["TVC:US10Y"], "BEARISH_GOLD")
        self.assertEqual(signals["NYMEX:CL1!"], "BULLISH_GOLD")

        regime = board["regime"]
        self.assertEqual(regime["regime_code"], "SAFE_HAVEN_RISK_OFF")
        self.assertEqual(
            regime["regime_label_fa"],
            macro.GLOBAL_REGIME_LABELS_FA["SAFE_HAVEN_RISK_OFF"],
        )
        self.assertEqual(regime["bullish_gold_count"], 8)
        self.assertEqual(regime["bearish_gold_count"], 4)
        self.assertEqual(regime["vix_price"], 21.4)
        self.assertEqual(regime["dxy_price"], 99.45)
        self.assertEqual(regime["dxy_change_pct"], 0.5)
        self.assertEqual(regime["us10y_price"], 4.25)
        self.assertEqual(regime["xau_price"], 4057.0)
        self.assertEqual(regime["xau_change_pct"], 0.35)
        self.assertEqual(regime["us_avg_change_pct"], 1.02)
        self.assertEqual(regime["china_avg_change_pct"], -1.07)
        self.assertEqual(regime["global_avg_change_pct"], -1.11)

    def test_executive_summary_synthesizes_the_ounce_and_melted_gold(self) -> None:
        board = macro.build_global_markets_intelligence(
            GLOBAL_SCANNER_ROWS, xau_usd=XAU_USD, melted_toman=MELTED_TOMAN
        )
        summary = board["regime"]["executive_summary_fa"]
        for fragment in (
            "سهام آمریکا",
            "۲۱.۴۰",
            "بورس‌های آسیا و اروپا",
            "بازده ۱۰ساله آمریکا",
            "۴,۰۵۷.۰۰",
            "۵۰,۱۰۵,۰۰۰",
            "آبشده",
            "اونس",
            macro.GLOBAL_REGIME_LABELS_FA["SAFE_HAVEN_RISK_OFF"],
        ):
            self.assertIn(fragment, summary)
        self.assertEqual(summary.count(". "), 1)
        self.assertTrue(summary.endswith("."))

    def test_regime_switches_with_dollar_yield_pressure(self) -> None:
        calm_rows = [
            _scanner_row("SP:SPX", 6849.25, 0.20),
            _scanner_row("TVC:DXY", 99.45, 0.65),
            _scanner_row("TVC:US10Y", 4.250, 0.10),
        ]
        regime = macro.build_global_markets_intelligence(calm_rows)["regime"]
        self.assertEqual(regime["regime_code"], "DOLLAR_YIELD_PRESSURE")

        risk_on_rows = [
            _scanner_row("SP:SPX", 6849.25, 1.10),
            _scanner_row("TVC:DXY", 99.45, -0.05),
        ]
        regime = macro.build_global_markets_intelligence(risk_on_rows)["regime"]
        self.assertEqual(regime["regime_code"], "US_EQUITY_RISK_ON")

        china_rows = [
            _scanner_row("SSE:000001", 3830.4, -1.20),
            _scanner_row("SP:SPX", 6849.25, 0.10),
        ]
        regime = macro.build_global_markets_intelligence(china_rows)["regime"]
        self.assertEqual(regime["regime_code"], "CHINA_ASIA_DEFENSIVE_BID")


class EquityNewsClassificationTests(unittest.TestCase):
    """Stock headlines get their own Persian category and causal analysis."""

    def test_us_stock_headlines_classify_with_causal_analysis(self) -> None:
        cases = (
            ("Wall Street plunges as VIX spikes above 22", "SUPPORTIVE"),
            ("Nasdaq jumps to record high on AI optimism", "DAMPENING"),
            ("S&P 500 falls 1.4% as growth fears build", "SUPPORTIVE"),
            ("ریزش بورس آمریکا؛ وال‌استریت منفی شد", "SUPPORTIVE"),
        )
        for headline, expected_impact in cases:
            with self.subTest(headline=headline):
                fields = macro.classify_news_item(headline)
                self.assertEqual(fields["topic_fa"], "بورس آمریکا و وال‌استریت")
                self.assertEqual(fields["category_code"], "US_STOCKS")
                self.assertEqual(fields["category_label_fa"], "بورس آمریکا")
                self.assertEqual(fields["impact_code"], expected_impact)
                self.assertEqual(
                    fields["impact_fa"],
                    macro.NEWS_IMPACT_LABELS_FA[expected_impact],
                )
                self.assertTrue(fields["analysis_fa"].endswith("."))
                self.assertIn("اونس", fields["analysis_fa"])

    def test_china_headlines_classify_and_treat_stimulus_as_supportive(self) -> None:
        cases = (
            ("China stocks slide as Shanghai and Hang Seng fall", "SUPPORTIVE"),
            ("PBOC stimulus lifts Chinese shares", "SUPPORTIVE"),
            ("Nikkei slides as Asian stocks slump", "SUPPORTIVE"),
            ("بورس چین و شانگهای در انتظار محرک اقتصادی چین", "SUPPORTIVE"),
        )
        for headline, expected_impact in cases:
            with self.subTest(headline=headline):
                fields = macro.classify_news_item(headline)
                self.assertEqual(fields["topic_fa"], "بورس چین و شرق آسیا")
                self.assertEqual(fields["category_code"], "CN_ASIA_STOCKS")
                self.assertEqual(fields["category_label_fa"], "بورس چین و آسیا")
                self.assertEqual(fields["impact_code"], expected_impact)
                self.assertTrue(fields["analysis_fa"].endswith("."))

    def test_europe_headlines_classify_into_their_own_category(self) -> None:
        cases = (
            ("DAX and FTSE slip as European stocks drop", "SUPPORTIVE"),
            ("Euro Stoxx 50 rallies on earnings beat", "DAMPENING"),
            ("Global stocks climb to a record close", "DAMPENING"),
            ("بورس اروپا و بورس لندن سبز ماند", "VOLATILE"),
        )
        for headline, expected_impact in cases:
            with self.subTest(headline=headline):
                fields = macro.classify_news_item(headline)
                self.assertEqual(fields["topic_fa"], "بورس‌های اروپا و جهان")
                self.assertEqual(fields["category_code"], "EU_GLOBAL_STOCKS")
                self.assertEqual(fields["category_label_fa"], "بورس اروپا و جهان")
                self.assertEqual(fields["impact_code"], expected_impact)
                self.assertTrue(fields["analysis_fa"].endswith("."))


    def test_existing_topics_keep_their_category_and_reference_assertions(self) -> None:
        items = macro.parse_news_feed(RSS_SAMPLE, source="Google News", now=NOW)
        auction, gold = items
        self.assertEqual(auction["topic_fa"], "حراج طلا و سکه ایران")
        self.assertEqual(auction["impact_code"], "DAMPENING")
        self.assertEqual(auction["category_code"], "IRAN_MARKET")
        self.assertEqual(auction["category_label_fa"], "طلا و ارز ایران")
        self.assertEqual(gold["topic_fa"], "اونس جهانی و بانک‌های مرکزی")
        self.assertEqual(gold["impact_code"], "SUPPORTIVE")
        self.assertEqual(gold["category_code"], "OUNCE_MACRO")
        self.assertEqual(gold["category_label_fa"], "اونس و اقتصاد کلان")
        for item in items:
            self.assertTrue(item["analysis_fa"])

        digest = macro.build_news_digest(items, limit=8)
        self.assertEqual(len(digest), 2)
        self.assertEqual(digest[0]["title"], gold["title"])

    def test_digest_keeps_every_category_before_recency_fill(self) -> None:
        items = [
            {
                "title": "حراج سکه بانک مرکزی فردا برگزار می‌شود",
                "published_epoch": 900,
            },
            {"title": "حراج شمش طلا با تقاضای بالا", "published_epoch": 890},
            {"title": "عرضه ارز بانک مرکزی در بازار آزاد", "published_epoch": 880},
            {"title": "دلار هرات و نرخ ارز امروز", "published_epoch": 870},
            {"title": "Wall Street rallies as Nasdaq jumps", "published_epoch": 600},
            {"title": "Shanghai and Hang Seng slide", "published_epoch": 500},
            {"title": "DAX and FTSE edge lower", "published_epoch": 400},
            {"title": "Gold hits record high as Fed cuts rates", "published_epoch": 300},
            {"title": "US sanctions widen geopolitical tension", "published_epoch": 200},
        ]
        digest = macro.build_news_digest(items, limit=12)
        self.assertEqual(len(digest), 9)
        self.assertEqual(
            {item["category_code"] for item in digest},
            {
                "IRAN_MARKET",
                "US_STOCKS",
                "CN_ASIA_STOCKS",
                "EU_GLOBAL_STOCKS",
                "OUNCE_MACRO",
                "GEOPOLITICS",
            },
        )
        self.assertEqual(
            [
                item["category_code"]
                for item in macro.build_news_digest(items, limit=3)
            ],
            ["IRAN_MARKET", "US_STOCKS", "CN_ASIA_STOCKS"],
        )
        self.assertEqual(len(macro.build_news_digest(items, limit=3)), 3)

    def test_macro_document_exposes_news_categories_and_topics(self) -> None:
        document = _macro_document()
        categories = document["news"]["categories"]
        self.assertEqual(
            [category["code"] for category in categories],
            list(macro.NEWS_CATEGORY_ORDER),
        )
        self.assertEqual(categories[0]["label_fa"], "طلا و ارز ایران")
        self.assertIn("بورس آمریکا و وال‌استریت", document["news"]["topics_fa"])
        self.assertIn("حراج طلا و سکه ایران", document["news"]["topics_fa"])
        self.assertEqual(len(document["news"]["topics_fa"]), 8)


class GlobalMarketRefreshTests(_WorkspaceTempDir):
    """Scanner wiring, offline safety, and cached board preservation."""

    def _refresh(self, output: Path, fetch_text) -> dict:
        return refresh_script.refresh(
            output_path=output,
            gold_sidecar_path=None,
            custom_iran_events=None,
            now=NOW,
            fetch_text=fetch_text,
        )

    def test_scanner_post_uses_every_canonical_ticker_and_column(self) -> None:
        captured: dict[str, object] = {}

        def fake_post(url, payload, timeout):
            captured["url"] = url
            captured["payload"] = payload
            captured["timeout"] = timeout
            return _scanner_payload()

        rows = refresh_script.fetch_tradingview_global_markets(
            timeout=4.5, post_json=fake_post
        )
        self.assertEqual(
            captured["url"], "https://scanner.tradingview.com/global/scan"
        )
        payload = captured["payload"]
        self.assertEqual(
            payload["symbols"]["tickers"], list(macro.GLOBAL_MARKET_SYMBOLS)
        )
        self.assertEqual(
            payload["columns"],
            [
                "name",
                "description",
                "close",
                "change",
                "change_abs",
                "Perf.W",
                "Perf.1M",
                "high",
                "low",
            ],
        )
        self.assertEqual(captured["timeout"], 4.5)
        self.assertEqual(len(rows), 18)
        self.assertEqual(rows[0]["s"], "SP:SPX")

    def test_post_http_json_builds_a_tradingview_json_post(self) -> None:
        response = mock.MagicMock()
        response.read.return_value = b'{"data": []}'
        response.headers.get_content_charset.return_value = "utf-8"
        context = mock.MagicMock()
        context.__enter__.return_value = response
        with mock.patch.object(
            refresh_script.urllib.request, "urlopen", return_value=context
        ) as urlopen:
            body = refresh_script.post_http_json(
                "https://scanner.tradingview.com/global/scan",
                {"columns": ["close"]},
                3.0,
            )
        self.assertEqual(json.loads(body), {"data": []})
        request = urlopen.call_args[0][0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            json.loads(request.data.decode("utf-8")), {"columns": ["close"]}
        )
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("Origin"), "https://www.tradingview.com")
        self.assertEqual(request.get_header("Referer"), "https://www.tradingview.com/")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 3.0)


    def test_news_queries_cover_the_equity_feeds_and_run_in_parallel(self) -> None:
        self.assertEqual(
            refresh_script.EQUITY_NEWS_QUERIES_EN,
            (
                "Wall Street S&P 500 Nasdaq VIX stock market",
                "China stock market Shanghai Hang Seng PBOC stimulus",
                "European stocks DAX FTSE Nikkei KOSPI Asian markets",
            ),
        )
        self.assertEqual(
            refresh_script.EQUITY_NEWS_QUERIES_FA,
            (
                "بورس آمریکا وال استریت نزدک فدرال رزرو",
                "بورس چین شانگهای هنگ کنگ بورس آسیا اروپا",
            ),
        )
        requested: list[str] = []

        def slow_fetch(url: str, timeout: float) -> str:
            requested.append(url)
            time.sleep(0.25)
            return RSS_SAMPLE

        started = time.monotonic()
        items, warnings = refresh_script.fetch_news_items(
            NOW, timeout=1.0, fetch_text=slow_fetch
        )
        elapsed = time.monotonic() - started
        self.assertEqual(len(requested), 11)
        self.assertEqual(warnings, [])
        self.assertTrue(items)
        self.assertLess(elapsed, 2.5)

    def test_refresh_populates_global_markets_without_touching_the_network(self) -> None:
        output = self._root / "snap" / macro.MACRO_SIDECAR_FILENAME
        with mock.patch.object(
            refresh_script.urllib.request,
            "urlopen",
            side_effect=AssertionError("real network call"),
        ) as urlopen, mock.patch.object(
            refresh_script,
            "post_http_json",
            side_effect=AssertionError("real network call"),
        ) as post_json:
            document = self._refresh(output, _ok_fetch)
        self.assertEqual(urlopen.call_count, 0)
        self.assertEqual(post_json.call_count, 0)

        board = document["global_markets"]
        self.assertEqual(board["status"], "OK")
        self.assertEqual(board["quote_count"], 18)
        self.assertEqual(document["sources"]["global_markets"], "ok")
        self.assertEqual(
            [quote["symbol"] for quote in board["quotes"]],
            list(macro.GLOBAL_MARKET_SYMBOLS),
        )
        self.assertEqual(board["regime"]["regime_code"], "SAFE_HAVEN_RISK_OFF")
        self.assertIn("آبشده", board["regime"]["executive_summary_fa"])
        self.assertEqual(document["status"], "OK")

        payload = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(payload["global_markets"]["quote_count"], 18)

    def test_offline_outage_preserves_cached_global_market_quotes(self) -> None:
        output = self._root / "snap" / macro.MACRO_SIDECAR_FILENAME
        first = self._refresh(output, _ok_fetch)
        online_symbols = [
            quote["symbol"] for quote in first["global_markets"]["quotes"]
        ]

        with mock.patch.object(
            refresh_script.urllib.request,
            "urlopen",
            side_effect=AssertionError("real network call"),
        ):
            cached = self._refresh(output, _offline_fetch)

        self.assertEqual(cached["sources"]["global_markets"], "cached")
        self.assertTrue(cached["sources"]["cache_used"])
        self.assertEqual(
            [quote["symbol"] for quote in cached["global_markets"]["quotes"]],
            online_symbols,
        )
        self.assertEqual(cached["global_markets"]["status"], "OK")
        self.assertEqual(
            cached["global_markets"]["regime"]["regime_code"],
            first["global_markets"]["regime"]["regime_code"],
        )
        self.assertEqual(
            cached["global_markets"]["quotes"][0]["price_text"],
            first["global_markets"]["quotes"][0]["price_text"],
        )
        self.assertIn("بازارهای جهانی", str(cached["fetch_warning"]))
        self.assertEqual(output.stat().st_mode & 0o777, 0o644)

    def test_scanner_outage_without_cache_reports_no_data(self) -> None:
        output = self._root / "snap" / macro.MACRO_SIDECAR_FILENAME
        document = self._refresh(output, _offline_fetch)
        self.assertEqual(document["sources"]["global_markets"], "error")
        self.assertEqual(document["global_markets"]["status"], "NO_DATA")
        self.assertEqual(document["global_markets"]["quotes"], [])

    def test_injected_post_json_is_used_instead_of_the_stub_fetch(self) -> None:
        output = self._root / "snap" / macro.MACRO_SIDECAR_FILENAME
        calls: list[str] = []

        def fake_post(url, payload, timeout):
            calls.append(url)
            return _scanner_payload()

        document = refresh_script.refresh(
            output_path=output,
            gold_sidecar_path=None,
            custom_iran_events=None,
            now=NOW,
            fetch_text=_ok_fetch,
            post_json=fake_post,
        )
        self.assertEqual(calls, ["https://scanner.tradingview.com/global/scan"])
        self.assertEqual(document["global_markets"]["quote_count"], 18)
        self.assertEqual(document["sources"]["global_markets"], "ok")

