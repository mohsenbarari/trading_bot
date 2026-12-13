"""Offline pure-stdlib tests for the V3.1 Phase 0B macro calendar engine."""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

import core.market_intelligence.macro_calendar_engine as mc

REPO_ROOT = Path(__file__).resolve().parents[1]
NEWS_DAEMON_PATH = REPO_ROOT / "scripts" / "run_news_intel_daemon.py"
TEHRAN = timezone(timedelta(hours=3, minutes=30))


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _sidecar_payload() -> dict[str, object]:
    return {
        "generated_at_utc": "2026-01-14T12:00:00Z",
        "calendar": {"events": []},
        "iran_domestic": {"events": []},
        "spotlight_events": [],
        "global_markets": {
            "quotes": [
                {"symbol": "SP:SPX", "price": 5000.0, "change_pct_1d": 0.4},
                {"symbol": "NASDAQ:NDX", "price": 17000.0, "change_pct_1d": 0.5},
                {"symbol": "CBOE:VIX", "price": 16.0, "change_pct_1d": -1.0},
                {"symbol": "TVC:US10Y", "price": 4.25, "change_pct_1d": 0.1},
                {"symbol": "TVC:DXY", "price": 103.2, "change_pct_1d": 0.05},
                {"symbol": "OANDA:XAUUSD", "price": 3000.0, "change_pct_1d": 0.2},
            ]
        },
        "news": {"items": [{"title": "SpaceX mega IPO filing"}]},
    }


def _stub_fetch_factory(rows: list[dict[str, object]], counter: dict[str, int]):
    def fetch_text(url: str, timeout: float = 8.0) -> str:
        if "tradingview" in url:
            counter["tv"] = counter.get("tv", 0) + 1
            return json.dumps({"status": "ok", "result": rows})
        counter["fe"] = counter.get("fe", 0) + 1
        return json.dumps([])

    return fetch_text


def _stub_post_factory(rows: list[dict[str, object]], counter: dict[str, int]):
    def post_json(url: str, payload: object, timeout: float = 8.0) -> str:
        counter["scanner"] = counter.get("scanner", 0) + 1
        return json.dumps({"data": rows})

    return post_json


class MasterCalendarTests(unittest.TestCase):
    """35-day 6-economy calendar, normalisation and tier filtering."""

    def test_country_normalisation_to_six_economies(self) -> None:
        self.assertEqual(mc.normalize_country("GB"), "UK")
        self.assertEqual(mc.normalize_country("GBR"), "UK")
        self.assertEqual(mc.normalize_country("DE"), "EU")
        self.assertEqual(mc.normalize_country("DEU"), "EU")
        self.assertEqual(mc.normalize_country("EUR"), "EU")
        for code in ("US", "CN", "JP", "IR"):
            self.assertEqual(mc.normalize_country(code), code)
        self.assertEqual(mc.normalize_country("USD"), "US")
        self.assertEqual(mc.PRIORITY_ECONOMIES, ("US", "CN", "EU", "JP", "UK", "IR"))

    def test_tier1_tier2_and_low_noise_filtering(self) -> None:
        self.assertEqual(
            mc.classify_event_importance("US", "Non Farm Payrolls", "High"),
            "RED_TIER1",
        )
        self.assertEqual(
            mc.classify_event_importance("DE", "ECB Interest Rate Decision", "High"),
            "RED_TIER1",
        )
        self.assertEqual(
            mc.classify_event_importance("GB", "BoE Interest Rate Decision", "High"),
            "RED_TIER1",
        )
        self.assertEqual(
            mc.classify_event_importance("CN", "PBOC Gold Reserves", "High"),
            "RED_TIER1",
        )
        self.assertEqual(
            mc.classify_event_importance("US", "Retail Sales m/m", "High"),
            "RED_TIER1",
        )
        self.assertEqual(
            mc.classify_event_importance("US", "Retail Sales m/m", "Medium"),
            "ORANGE_TIER2",
        )
        self.assertEqual(
            mc.classify_event_importance("US", "PPI m/m", "High"),
            "ORANGE_TIER2",
        )
        self.assertEqual(
            mc.classify_event_importance("US", "NVDA Earnings Release", "High"),
            "ORANGE_TIER2",
        )
        self.assertEqual(
            mc.classify_event_importance("GB", "BoE Gov Bailey Speaks", "High"),
            "ORANGE_TIER2",
        )
        self.assertEqual(
            mc.classify_event_importance("EU", "ECB President Lagarde Speaks", "High"),
            "ORANGE_TIER2",
        )
        self.assertEqual(
            mc.classify_event_importance("JP", "Final GDP Price Index y/y", "High"),
            "ORANGE_TIER2",
        )
        self.assertEqual(
            mc.classify_event_importance("EU", "Revised GDP q/q", "Medium"),
            "ORANGE_TIER2",
        )
        self.assertEqual(
            mc.classify_event_importance("EU", "Revised GDP q/q", "High"),
            "RED_TIER1",
        )
        self.assertEqual(
            mc.classify_event_importance("IR", "IAEA Board of Governors", "High"),
            "ORANGE_TIER2",
        )
        self.assertIsNone(
            mc.classify_event_importance("US", "Some Routine Speech", "Low")
        )
        self.assertIsNone(mc.classify_event_importance("SG", "PMI", "High"))

    def test_channel_maps_never_send_iran_auction_to_xau(self) -> None:
        auction = mc.compute_channel_map(
            "IR",
            "Iran Center for Gold & Currency Exchange bullion/coin auction",
            "IR_GOLD_COIN_AUCTION",
        )
        self.assertEqual(auction, ["BUBBLE", "HERAT"])
        self.assertNotIn("XAU", auction)
        self.assertEqual(
            mc.compute_channel_map("IR", "CBI FX Supply", "IR_CBI_FX_SUPPLY"),
            ["HERAT", "BUBBLE"],
        )
        self.assertEqual(
            mc.compute_channel_map("IR", "IAEA Board of Governors", "IR_IAEA_BOARD"),
            ["HERAT", "XAU"],
        )
        self.assertEqual(mc.compute_channel_map("US", "CPI y/y"), ["XAU"])

    def test_official_schedule_pboc_auctions_iaea(self) -> None:
        now = _utc(2026, 2, 20, 10, 0)
        events = mc.generate_official_recurring_events(
            now, custom_iran_events_path=None
        )
        archetypes = {event["archetype"] for event in events}
        self.assertIn("CN_PBOC_GOLD_RESERVES", archetypes)
        self.assertIn("IR_GOLD_COIN_AUCTION", archetypes)
        self.assertIn("IR_IAEA_BOARD", archetypes)

        pboc = next(e for e in events if e["archetype"] == "CN_PBOC_GOLD_RESERVES")
        pboc_dt = datetime.fromtimestamp(pboc["event_epoch"], timezone.utc)
        self.assertEqual((pboc_dt.day, pboc_dt.hour, pboc_dt.minute), (7, 8, 0))
        self.assertFalse(pboc["is_exact_time"])
        self.assertEqual(pboc["country"], "CN")
        self.assertEqual(pboc["channel_map"], ["XAU"])
        self.assertEqual(pboc["importance"], "RED_TIER1")
        self.assertEqual(pboc["source"], "official_schedule_pboc")

        auctions = [e for e in events if e["archetype"] == "IR_GOLD_COIN_AUCTION"]
        self.assertGreaterEqual(len(auctions), 4)
        for auction in auctions:
            local = datetime.fromtimestamp(auction["event_epoch"], TEHRAN)
            self.assertIn(local.weekday(), (6, 1))
            self.assertEqual((local.hour, local.minute), (12, 0))
            # Unconfirmed recurring placeholders are demoted to a watch tier.
            self.assertFalse(auction["is_exact_time"])
            self.assertEqual(auction["importance"], "ORANGE_TIER2")
            self.assertEqual(auction["channel_map"], ["BUBBLE", "HERAT"])
            self.assertEqual(auction["source"], "recurring_watch_ir_auction")
            self.assertFalse(auction["schedule_confirmed"])
            self.assertFalse(auction["raw_payload"]["schedule_confirmed"])
            self.assertTrue(auction["raw_payload"]["recurring"])
            self.assertTrue(auction["tehran_dt_fa"])

        iaea = next(e for e in events if e["archetype"] == "IR_IAEA_BOARD")
        iaea_dt = datetime.fromtimestamp(iaea["event_epoch"], timezone.utc)
        self.assertEqual(iaea_dt.weekday(), 0)
        self.assertIn(iaea_dt.month, (3, 6, 9, 11))
        self.assertEqual(iaea["importance"], "ORANGE_TIER2")
        self.assertEqual(iaea["channel_map"], ["HERAT", "XAU"])

    def test_custom_iran_events_file_is_loaded_fail_open(self) -> None:
        now = _utc(2026, 2, 20, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "iran-custom-events.json"
            path.write_text(
                json.dumps(
                    {
                        "events": [
                            {
                                "event_time_utc": "2026-02-25T07:00:00Z",
                                "title_fa": "تعطیلی سراسری بازار طلا",
                                "archetype": "IR_GOLD_COIN_AUCTION",
                                "importance": "High",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            events = mc.generate_official_recurring_events(
                now, custom_iran_events_path=path
            )
        custom = [e for e in events if e["source"] == "custom_iran_events"]
        self.assertEqual(len(custom), 1)
        self.assertEqual(custom[0]["title_fa"], "تعطیلی سراسری بازار طلا")
        self.assertEqual(custom[0]["importance"], "RED_TIER1")
        self.assertIsInstance(
            mc.generate_official_recurring_events(
                now, custom_iran_events_path=Path("/missing/iran.json")
            ),
            list,
        )


class FeedFetcherTests(unittest.TestCase):
    """Injectable live feed fetchers (100% offline)."""

    def test_tradingview_normalizes_de_and_gb_and_drops_noise(self) -> None:
        rows = [
            {
                "title": "ECB Interest Rate Decision",
                "country": "DE",
                "date": "2026-02-20T12:15:00Z",
                "importance": 1,
                "forecast": "2.0%",
            },
            {
                "title": "BoE Interest Rate Decision",
                "country": "GB",
                "date": "2026-02-20T12:00:00Z",
                "importance": 1,
            },
            {
                "title": "Some Routine Low Event",
                "country": "US",
                "date": "2026-02-20T13:00:00Z",
                "importance": -1,
            },
        ]
        counter: dict[str, int] = {}
        events, fetch_ms = mc.fetch_tradingview_35d_calendar(
            _utc(2026, 2, 20, 10, 0),
            fetch_text=_stub_fetch_factory(rows, counter),
        )
        countries = {event["country"] for event in events}
        self.assertEqual(countries, {"EU", "UK"})
        self.assertEqual(counter["tv"], 1)
        self.assertIsInstance(fetch_ms, float)
        self.assertTrue(all(event["importance"] == "RED_TIER1" for event in events))
        self.assertEqual(len(events), 2)

    def test_faireconomy_maps_currency_codes(self) -> None:
        rows = [
            {
                "title": "CPI m/m",
                "country": "USD",
                "date": "2026-02-20T13:30:00+00:00",
                "impact": "High",
                "forecast": "0.3%",
            },
            {
                "title": "ECB Press Conference",
                "country": "EUR",
                "date": "2026-02-20T13:45:00+00:00",
                "impact": "High",
            },
        ]
        counter: dict[str, int] = {}

        def faireconomy_fetch(url: str, timeout: float = 8.0) -> str:
            counter["fe"] = counter.get("fe", 0) + 1
            return json.dumps(rows)

        events, _ = mc.fetch_faireconomy_calendars(
            fetch_text=faireconomy_fetch, now_epoch=_utc(2026, 2, 20, 10, 0)
        )
        self.assertEqual({event["country"] for event in events}, {"US", "EU"})
        self.assertEqual(counter["fe"], 2)  # this-week + next-week

    def test_megacap_scanner_and_earnings_events(self) -> None:
        now = _utc(2026, 2, 20, 10, 0)
        earnings = _utc(2026, 2, 25, 21, 0)
        rows = [
            {"s": "NASDAQ:NVDA", "d": [120.5, -5.2, earnings, earnings - 90 * 86400, 3e12]},
            {"s": "NASDAQ:AAPL", "d": [200.0, 1.1, None, None, 2.5e12]},
        ]
        counter: dict[str, int] = {}
        watch, fetch_ms = mc.fetch_us_megacap_watch(
            post_json=_stub_post_factory(rows, counter)
        )
        self.assertEqual(counter["scanner"], 1)
        self.assertEqual(watch[0]["ticker"], "NVDA")
        self.assertEqual(watch[0]["change_pct_1d"], -5.2)
        self.assertEqual(watch[0]["next_earnings_epoch"], earnings)
        self.assertIsInstance(fetch_ms, float)
        events = mc.megacap_earnings_events(watch, now_epoch=now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["archetype"], "US_MEGACAP_EARNINGS")
        self.assertEqual(events[0]["importance"], "ORANGE_TIER2")
        self.assertEqual(events[0]["source"], "tradingview_america_scanner")


class StoreRevisionTests(unittest.TestCase):
    """Immutable ``initial_actual``, revised actual, schedule history, companions."""

    def _store(self, tmp: str) -> mc.MacroCalendarStore:
        store = mc.MacroCalendarStore(Path(tmp) / "macro_calendar.sqlite3")
        store.init_schema()
        return store

    def test_initial_actual_immutable_and_revision_tracked(self) -> None:
        base = _utc(2026, 1, 15, 13, 30)
        now = _utc(2026, 1, 15, 13, 32)
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            events = [
                mc.build_calendar_event(
                    country="US",
                    title_en="Non Farm Payrolls",
                    event_epoch=base,
                    importance="High",
                    actual=250.0,
                    forecast=230.0,
                    unit="K",
                ),
                mc.build_calendar_event(
                    country="US",
                    title_en="Unemployment Rate",
                    event_epoch=base,
                    importance="High",
                    actual=4.2,
                    forecast=4.1,
                    unit="%",
                ),
                mc.build_calendar_event(
                    country="US",
                    title_en="Average Hourly Earnings",
                    event_epoch=base,
                    importance="High",
                    actual=0.4,
                    forecast=0.3,
                    unit="%",
                ),
            ]
            first = store.upsert_events(events, now)
            self.assertEqual(first["inserted"], 3)
            self.assertEqual(len(first["newly_released"]), 3)
            nfp = store.get_event(events[0]["event_id"])
            self.assertEqual(nfp["initial_actual"], 250.0)
            self.assertIsNone(nfp["revised_actual"])
            self.assertIsNotNone(nfp["initial_surprise_z"])
            companions = nfp["companion_indicators"]
            self.assertEqual(len(companions), 2)
            titles = {item["title_en"] for item in companions}
            self.assertEqual(
                titles, {"Unemployment Rate", "Average Hourly Earnings"}
            )

            revised = mc.build_calendar_event(
                country="US",
                title_en="Non Farm Payrolls",
                event_epoch=base,
                importance="High",
                actual=215.0,
                forecast=230.0,
                unit="K",
            )
            second = store.upsert_events([revised], now + 180)
            self.assertEqual(second["updated"], 1)
            self.assertEqual(second["newly_released"], [])
            nfp2 = store.get_event(events[0]["event_id"])
            self.assertEqual(nfp2["initial_actual"], 250.0)  # immutable!
            self.assertEqual(nfp2["initial_actual_epoch"], now)
            self.assertEqual(nfp2["revised_actual"], 215.0)
            self.assertEqual(nfp2["revised_actual_epoch"], now + 180)
            self.assertNotEqual(nfp2["surprise_z"], nfp2["initial_surprise_z"])
            store.close()

    def test_schedule_time_shift_appends_revision_history(self) -> None:
        base = _utc(2026, 1, 15, 13, 30)
        now = _utc(2026, 1, 15, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            event = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base,
                importance="High",
                forecast=3.2,
            )
            store.upsert_events([event], now)
            shifted = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base + 1800,
                importance="High",
                forecast=3.2,
            )
            self.assertEqual(shifted["event_id"], event["event_id"])
            store.upsert_events([shifted], now + 600)
            row = store.get_event(event["event_id"])
            self.assertEqual(row["event_epoch"], base + 1800)
            self.assertEqual(row["event_time_utc"], "2026-01-15T14:00:00Z")
            self.assertEqual(len(row["schedule_revision_history"]), 1)
            revision = row["schedule_revision_history"][0]
            self.assertEqual(revision["old_event_epoch"], base)
            self.assertEqual(revision["new_event_epoch"], base + 1800)
            self.assertEqual(revision["observed_epoch"], now + 600)
            store.close()

    def test_premature_actual_rejected_and_forecast_frozen(self) -> None:
        base = _utc(2026, 1, 15, 13, 30)
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            forecast_only = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base,
                importance="High",
                forecast=3.2,
                previous=3.1,
            )
            store.upsert_events([forecast_only], base - 600)
            # A "release" observed 120s before the event cannot be real.
            premature = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base,
                importance="High",
                forecast=3.2,
                actual=9.9,
            )
            store.upsert_events([premature], base - 120)
            row = store.get_event(forecast_only["event_id"])
            self.assertIsNone(row["initial_actual"])
            self.assertEqual(row["forecast"], 3.2)

            # Same rule applies to a brand-new row (no prior merge path).
            fresh_premature = mc.build_calendar_event(
                country="US",
                title_en="PPI m/m",
                event_epoch=base,
                importance="High",
                forecast=0.2,
                actual=9.9,
            )
            store.upsert_events([fresh_premature], base - 120)
            fresh_row = store.get_event(fresh_premature["event_id"])
            self.assertIsNone(fresh_row["initial_actual"])

            # A genuine post-release actual is captured...
            released = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base,
                importance="High",
                forecast=3.2,
                actual=3.4,
            )
            store.upsert_events([released], base + 60)
            row = store.get_event(forecast_only["event_id"])
            self.assertEqual(row["initial_actual"], 3.4)
            frozen_updated_epoch = row["forecast_updated_epoch"]

            # ...and the pre-release consensus forecast is frozen afterwards.
            revised_forecast = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base,
                importance="High",
                forecast=3.6,
                actual=3.4,
            )
            store.upsert_events([revised_forecast], base + 600)
            row = store.get_event(forecast_only["event_id"])
            self.assertEqual(row["forecast"], 3.2)
            self.assertEqual(row["forecast_updated_epoch"], frozen_updated_epoch)
            self.assertEqual(row["initial_actual"], 3.4)
            store.close()

    def test_duplicate_batch_items_keep_the_richest_entry(self) -> None:
        base = _utc(2026, 1, 15, 13, 30)
        now = _utc(2026, 1, 15, 13, 32)
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            thin = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base,
                importance="High",
            )
            thin.pop("event_id", None)
            # Force a weak duplicate (no forecast/previous/actual).
            thin["event_id"] = mc.canonical_event_id("US", "US_CPI", "CPI y/y", base)
            rich = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base,
                importance="High",
                forecast=3.2,
                previous=3.1,
                actual=3.4,
            )
            stats = store.upsert_events([thin, rich], now)
            self.assertEqual(stats["inserted"], 1)
            row = store.get_event(rich["event_id"])
            self.assertEqual(row["forecast"], 3.2)
            self.assertEqual(row["previous"], 3.1)
            self.assertEqual(row["initial_actual"], 3.4)
            store.close()

    def test_same_day_hour_collision_is_disambiguated(self) -> None:
        base = _utc(2026, 1, 15, 9, 0)
        events = [
            mc.build_calendar_event(
                country="US", title_en="CPI y/y", event_epoch=base, importance="High"
            ),
            mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=base + 3600,
                importance="High",
            ),
        ]
        unique = mc._assign_canonical_ids(events)
        self.assertEqual(len({event["event_id"] for event in unique}), 2)
        self.assertTrue(any("0900utc" in event["event_id"] for event in unique))


class EquityWatchTests(unittest.TestCase):
    """US equity / mega-cap / IPO hypothesis tagging."""

    def _markets(
        self, spx: float, ndx: float, vix: float, xau: float
    ) -> dict[str, object]:
        return {
            "quotes": [
                {"symbol": "SP:SPX", "price": 5000.0, "change_pct_1d": spx},
                {"symbol": "NASDAQ:NDX", "price": 17000.0, "change_pct_1d": ndx},
                {"symbol": "CBOE:VIX", "price": vix, "change_pct_1d": 1.0},
                {"symbol": "TVC:US10Y", "price": 4.2, "change_pct_1d": 0.2},
                {"symbol": "TVC:DXY", "price": 103.0, "change_pct_1d": 0.1},
                {"symbol": "OANDA:XAUUSD", "price": 3000.0, "change_pct_1d": xau},
            ]
        }

    def test_phase1_margin_call_liquidation(self) -> None:
        snap = mc.evaluate_us_equity_watch(
            self._markets(-2.6, -3.1, 30.0, -1.2), now_epoch=_utc(2026, 1, 14, 20, 0)
        )
        self.assertEqual(snap["equity_regime_tag"], "PHASE1_MARGIN_CALL_LIQUIDATION")
        self.assertTrue(snap["experimental_prior"])
        self.assertEqual(snap["indices"]["SPX"]["change_pct_1d"], -2.6)

    def test_phase2_safe_haven_rotation(self) -> None:
        snap = mc.evaluate_us_equity_watch(
            self._markets(-1.5, -1.8, 22.0, 0.9), now_epoch=_utc(2026, 1, 14, 20, 0)
        )
        self.assertEqual(snap["equity_regime_tag"], "PHASE2_SAFE_HAVEN_ROTATION")
        self.assertTrue(snap["experimental_prior"])

    def test_tech_shock_from_megacap_mover(self) -> None:
        snap = mc.evaluate_us_equity_watch(
            self._markets(0.1, 0.2, 16.0, 0.1),
            [{"ticker": "NVDA", "change_pct_1d": -5.0, "close": 120.0}],
            now_epoch=_utc(2026, 1, 14, 20, 0),
        )
        self.assertEqual(snap["equity_regime_tag"], "TECH_SHOCK_WATCH")
        self.assertEqual(snap["big_movers"][0]["ticker"], "NVDA")

    def test_tech_shock_from_spacex_and_anthropic_headlines(self) -> None:
        snap = mc.evaluate_us_equity_watch(
            self._markets(0.1, 0.2, 16.0, 0.1),
            [],
            ["SpaceX mega IPO filing", {"title": "آنتروپیک و عرضه اولیه"}],
            now_epoch=_utc(2026, 1, 14, 20, 0),
        )
        self.assertEqual(snap["equity_regime_tag"], "TECH_SHOCK_WATCH")
        self.assertEqual(len(snap["tech_ipo_shock_headlines"]), 2)

    def test_risk_on_and_normal(self) -> None:
        risk = mc.evaluate_us_equity_watch(
            self._markets(1.3, 1.6, 15.0, 0.1), now_epoch=_utc(2026, 1, 14, 20, 0)
        )
        self.assertEqual(risk["equity_regime_tag"], "RISK_ON_EQUITY_RALLY")
        normal = mc.evaluate_us_equity_watch(
            self._markets(0.2, 0.1, 17.0, 0.2), now_epoch=_utc(2026, 1, 14, 20, 0)
        )
        self.assertEqual(normal["equity_regime_tag"], "EQUITY_NORMAL")
        self.assertTrue(normal["experimental_prior"])


class HorizonShieldTests(unittest.TestCase):
    """Horizon-aware pre-event volatility shield edge cases."""

    def setUp(self) -> None:
        self.cpi_epoch = _utc(2026, 1, 21, 13, 30)
        self.cpi = mc.build_calendar_event(
            country="US",
            title_en="CPI y/y",
            event_epoch=self.cpi_epoch,
            importance="High",
            forecast=3.2,
            previous=3.1,
        )

    def test_t_minus_60m_only_long_horizons_span(self) -> None:
        result = mc.evaluate_horizon_event_shields(
            [self.cpi], tick_epoch=self.cpi_epoch - 3_600
        )
        verdicts = result["horizons"]
        self.assertEqual(verdicts["30m"]["shield_mode"], "CLEAR")
        self.assertFalse(verdicts["30m"]["spans_red_event"])
        for horizon in ("60m", "240m"):
            block = verdicts[horizon]
            self.assertEqual(block["shield_mode"], "HORIZON_SPANS_RED_EVENT")
            self.assertTrue(block["spans_red_event"])
            self.assertFalse(block["enforce_abstain"])
            self.assertEqual(block["widen_band_prior"], 1.25)
            self.assertEqual(len(block["spanning_events"]), 1)
            scenarios = block["spanning_events"][0]["pre_event_scenarios"]
            for key in ("ABOVE_FORECAST", "INLINE", "BELOW_FORECAST"):
                self.assertIn(key, scenarios)
                self.assertIn("expected_xau_bps", scenarios[key])
        self.assertTrue(result["any_spanning_red"])
        self.assertFalse(result["any_active_abstain"])
        self.assertEqual(
            result["active_event_cluster_key"], f"EVENT:{self.cpi['event_id']}"
        )

    def test_t_minus_15m_active_abstain_for_all_horizons(self) -> None:
        result = mc.evaluate_horizon_event_shields(
            [self.cpi], tick_epoch=self.cpi_epoch - 900
        )
        for block in result["horizons"].values():
            self.assertEqual(block["shield_mode"], "ACTIVE_ABSTAIN_SHIELD")
            self.assertTrue(block["enforce_abstain"])
            self.assertEqual(block["abstain_reason"], "PRE_EVENT_VOLATILITY_SHIELD")
            self.assertEqual(block["widen_band_prior"], 1.35)
            self.assertEqual(len(block["blocking_events"]), 1)
            self.assertEqual(block["blocking_events"][0]["minutes_to_event"], 15.0)
        self.assertTrue(result["any_active_abstain"])

    def test_delayed_actual_extends_shield_past_t_plus_5m(self) -> None:
        result = mc.evaluate_horizon_event_shields(
            [self.cpi], tick_epoch=self.cpi_epoch + 480
        )
        for block in result["horizons"].values():
            self.assertEqual(block["shield_mode"], "ACTIVE_ABSTAIN_SHIELD")
            self.assertTrue(block["enforce_abstain"])
            self.assertEqual(
                block["abstain_reason"], "DELAYED_ACTUAL_SHIELD_EXTENSION"
            )
        self.assertTrue(result["any_active_abstain"])

    def test_actual_arrival_transitions_to_post_release_window(self) -> None:
        released = dict(self.cpi)
        released["initial_actual"] = 3.4
        released["initial_actual_epoch"] = self.cpi_epoch + 420
        result = mc.evaluate_horizon_event_shields(
            [released], tick_epoch=self.cpi_epoch + 480
        )
        for block in result["horizons"].values():
            self.assertEqual(block["shield_mode"], "POST_RELEASE_REACTION_WINDOW")
            self.assertFalse(block["enforce_abstain"])
        self.assertFalse(result["any_active_abstain"])

    def test_future_actual_epoch_is_ignored_and_shield_identical(self) -> None:
        # Inside the delayed-actual window: the shield must fire identically
        # whether ``initial_actual`` is None or 1.0 when its epoch is in the
        # future (a future actual has not been observed yet).
        tick = self.cpi_epoch + 480
        without_actual = mc.evaluate_horizon_event_shields(
            [self.cpi], tick_epoch=tick
        )
        with_future_actual = dict(self.cpi)
        with_future_actual["initial_actual"] = 1.0
        with_future_actual["initial_actual_epoch"] = tick + 900
        future = mc.evaluate_horizon_event_shields(
            [with_future_actual], tick_epoch=tick
        )
        for horizon in ("30m", "60m", "240m"):
            base_block = without_actual["horizons"][horizon]
            future_block = future["horizons"][horizon]
            self.assertEqual(base_block["shield_mode"], "ACTIVE_ABSTAIN_SHIELD")
            self.assertEqual(
                future_block["shield_mode"], base_block["shield_mode"]
            )
            self.assertEqual(
                future_block["abstain_reason"], "DELAYED_ACTUAL_SHIELD_EXTENSION"
            )
            self.assertEqual(
                future_block["abstain_reason"], base_block["abstain_reason"]
            )
            compact = future_block["blocking_events"][0]
            self.assertIsNone(compact["initial_actual"])
        self.assertTrue(future["any_active_abstain"])

    def test_unconfirmed_recurring_auction_never_blocks_horizons(self) -> None:
        starter = mc.generate_official_recurring_events(
            self.cpi_epoch, custom_iran_events_path=None
        )
        auction = next(
            event
            for event in starter
            if event["archetype"] == "IR_GOLD_COIN_AUCTION"
            and event["event_epoch"] > self.cpi_epoch
        )
        # A demoted recurring watch is ORANGE_TIER2 -> never considered at all.
        self.assertEqual(auction["importance"], "ORANGE_TIER2")
        result = mc.evaluate_horizon_event_shields(
            [auction], tick_epoch=auction["event_epoch"] - 900, channel="BUBBLE"
        )
        self.assertFalse(result["any_active_abstain"])
        self.assertFalse(result["any_spanning_red"])
        # A legacy row that still says RED_TIER1 must also be skipped by source.
        legacy = dict(auction)
        legacy["importance"] = "RED_TIER1"
        legacy_result = mc.evaluate_horizon_event_shields(
            [legacy], tick_epoch=auction["event_epoch"] - 900, channel="BUBBLE"
        )
        self.assertFalse(legacy_result["any_active_abstain"])
        self.assertFalse(legacy_result["any_spanning_red"])

    def test_shield_expires_after_max_delay_without_actual(self) -> None:
        result = mc.evaluate_horizon_event_shields(
            [self.cpi], tick_epoch=self.cpi_epoch + 2_000
        )
        for block in result["horizons"].values():
            self.assertEqual(block["shield_mode"], "CLEAR")
        self.assertFalse(result["any_active_abstain"])

    def test_channel_isolation_auction_shields_bubble_not_xau(self) -> None:
        auction = mc.build_calendar_event(
            country="IR",
            title_en="Iran Center for Gold & Currency Exchange bullion/coin auction",
            event_epoch=self.cpi_epoch,
            importance="RED_TIER1",
            archetype="IR_GOLD_COIN_AUCTION",
        )
        tick = self.cpi_epoch - 900
        bubble = mc.evaluate_horizon_event_shields(
            [auction], tick_epoch=tick, channel="BUBBLE"
        )
        self.assertEqual(
            bubble["horizons"]["30m"]["shield_mode"], "ACTIVE_ABSTAIN_SHIELD"
        )
        xau = mc.evaluate_horizon_event_shields(
            [auction], tick_epoch=tick, channel="XAU"
        )
        self.assertEqual(xau["horizons"]["30m"]["shield_mode"], "CLEAR")
        self.assertFalse(xau["any_active_abstain"])

    def test_non_red_events_are_ignored(self) -> None:
        orange = mc.build_calendar_event(
            country="US",
            title_en="PPI m/m",
            event_epoch=self.cpi_epoch,
            importance="Medium",
        )
        self.assertEqual(orange["importance"], "ORANGE_TIER2")
        result = mc.evaluate_horizon_event_shields(
            [orange], tick_epoch=self.cpi_epoch - 900
        )
        self.assertFalse(result["any_active_abstain"])
        self.assertFalse(result["any_spanning_red"])


class SniperTests(unittest.TestCase):
    """Event-clock sniper activation and latency audit."""

    def test_sniper_window_and_recommended_poll(self) -> None:
        cpi_epoch = _utc(2026, 1, 21, 13, 30)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "macro_calendar.sqlite3"
            store = mc.MacroCalendarStore(db)
            store.init_schema()
            event = mc.build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=cpi_epoch,
                importance="High",
                forecast=3.2,
            )
            store.upsert_events([event], cpi_epoch - 600)
            store.close()
            self.assertFalse(
                mc.should_activate_sniper(db, now_epoch=cpi_epoch - 3_600)["active"]
            )
            active = mc.should_activate_sniper(db, now_epoch=cpi_epoch - 60)
            self.assertTrue(active["active"])
            self.assertEqual(active["recommended_poll_sec"], 25)
            self.assertEqual(active["target_events"][0]["event_id"], event["event_id"])
            self.assertFalse(
                mc.should_activate_sniper(db, now_epoch=cpi_epoch + 1_300)["active"]
            )

    def test_sniper_poll_captures_actual_and_latency(self) -> None:
        cpi_epoch = _utc(2026, 1, 21, 13, 30)
        rows = [
            {
                "title": "CPI y/y",
                "country": "US",
                "date": "2026-01-21T13:30:00Z",
                "importance": 1,
                "forecast": "3.2%",
                "previous": "3.1%",
                "actual": "3.4%",
            }
        ]
        counter: dict[str, int] = {}
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "macro_calendar.sqlite3"
            result = mc.run_event_clock_sniper_poll(
                db,
                now_epoch=cpi_epoch + 90,
                fetch_text=_stub_fetch_factory(rows, counter),
            )
            self.assertEqual(result["status"], "OK")
            self.assertTrue(result["sniper_active"])
            self.assertEqual(len(result["newly_released"]), 1)
            released = result["newly_released"][0]
            self.assertEqual(released["initial_actual"], 3.4)
            self.assertIsNotNone(released["surprise_z"])
            self.assertAlmostEqual(released["source_to_detect_sec"], 90.0, places=2)
            latency = result["latency"]
            for key in ("fetch_ms", "parse_store_ms", "analysis_ms"):
                self.assertIn(key, latency)
                self.assertIsInstance(latency[key], float)
            store = mc.MacroCalendarStore(db)
            rows_log = store.recent_latency()
            self.assertEqual(len(rows_log), 1)
            self.assertEqual(rows_log[0]["run_mode"], "SNIPER_POLL")
            self.assertIsNotNone(rows_log[0]["fetch_ms"])
            self.assertIsNotNone(rows_log[0]["parse_store_ms"])
            self.assertIsNotNone(rows_log[0]["analysis_ms"])
            self.assertAlmostEqual(rows_log[0]["source_to_detect_sec"], 90.0, places=2)
            store.close()


class CycleAndRoadmapTests(unittest.TestCase):
    """Smart 30m cadence, atomic JSON, monthly/weekly roadmaps, isolation."""

    def _rows(self) -> list[dict[str, object]]:
        return [
            {
                "title": "CPI y/y",
                "country": "US",
                "date": "2026-01-21T13:30:00Z",
                "importance": 1,
                "forecast": "3.2%",
                "previous": "3.1%",
            },
            {
                "title": "ECB Interest Rate Decision",
                "country": "DE",
                "date": "2026-01-22T12:15:00Z",
                "importance": 1,
                "forecast": "2.0%",
            },
        ]

    def test_cycle_is_smart_cadenced_atomic_and_isolated(self) -> None:
        now = _utc(2026, 1, 14, 12, 0)
        counter: dict[str, int] = {}
        scanner = [{"s": "NASDAQ:NVDA", "d": [120.0, -5.2, _utc(2026, 1, 21, 21, 0), None, 3e12]}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "macro_calendar.sqlite3"
            latest = root / "macro_calendar_latest.json"
            sidecar = root / "sidecar.json"
            sidecar.write_text(json.dumps(_sidecar_payload()), encoding="utf-8")
            before = sidecar.read_bytes()
            first = mc.run_macro_calendar_cycle(
                db_path=db,
                latest_json_path=latest,
                sidecar_path=sidecar,
                custom_iran_events_path=None,
                now_epoch=now,
                fetch_text=_stub_fetch_factory(self._rows(), counter),
                post_json=_stub_post_factory(scanner, counter),
            )
            self.assertEqual(first["last_cycle"]["mode"], "FULL_REFRESH")
            self.assertEqual(counter["tv"], 1)
            self.assertEqual(counter["fe"], 2)
            self.assertTrue(latest.exists())
            payload = json.loads(latest.read_text(encoding="utf-8"))
            for key in (
                "schema_version",
                "generated_utc",
                "as_of_epoch",
                "available",
                "last_cycle",
                "counts",
                "sniper",
                "horizon_shields",
                "equity_watch",
                "weekly_roadmap",
                "monthly_roadmap",
                "latency_audit",
            ):
                self.assertIn(key, payload)
            self.assertEqual(payload["schema_version"], mc.MACRO_CALENDAR_SCHEMA_VERSION)
            self.assertGreater(payload["counts"]["total"], 10)
            self.assertGreater(payload["counts"]["red_tier1"], 0)
            self.assertGreater(payload["monthly_roadmap"]["event_count"], 10)
            self.assertEqual(payload["monthly_roadmap"]["days_ahead"], 35)
            self.assertEqual(
                payload["weekly_roadmap"]["window_end_epoch"]
                - payload["weekly_roadmap"]["as_of_epoch"],
                7 * 86_400,
            )
            self.assertGreater(
                payload["monthly_roadmap"]["by_economy"]["IR"]["count"], 0
            )
            self.assertEqual(
                payload["equity_watch"]["equity_regime_tag"], "TECH_SHOCK_WATCH"
            )
            self.assertEqual(
                sorted(payload["horizon_shields"]["horizons"]),
                ["240m", "30m", "60m"],
            )
            self.assertEqual(payload["last_cycle"]["status"], "OK")

            second = mc.run_macro_calendar_cycle(
                db_path=db,
                latest_json_path=latest,
                sidecar_path=sidecar,
                custom_iran_events_path=None,
                now_epoch=now + 180,
                fetch_text=_stub_fetch_factory(self._rows(), counter),
                post_json=_stub_post_factory(scanner, counter),
            )
            self.assertEqual(second["last_cycle"]["mode"], "CACHED")
            self.assertEqual(counter["tv"], 1)  # 30-minute cadence protects quota
            self.assertEqual(counter["fe"], 2)
            self.assertEqual(counter["scanner"], 1)  # CACHED reuses cached megacaps
            self.assertGreaterEqual(first["latency_audit"]["count"], 1)
            self.assertEqual(
                first["latency_audit"]["recent"][0]["run_mode"], "REGULAR_REFRESH"
            )
            self.assertEqual(len(second["equity_watch"]["megacaps"]), 1)
            refreshed = json.loads(latest.read_text(encoding="utf-8"))
            self.assertEqual(refreshed["last_cycle"]["mode"], "CACHED")
            self.assertEqual(refreshed["as_of_epoch"], now + 180)
            self.assertEqual(sidecar.read_bytes(), before)
            files = {path.name for path in root.iterdir()}
            self.assertIn("macro_calendar.sqlite3", files)
            self.assertNotIn("news_intel.sqlite3", files)

    def test_force_refresh_bypasses_cadence(self) -> None:
        now = _utc(2026, 1, 14, 12, 0)
        counter: dict[str, int] = {}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = dict(
                db_path=root / "cal.sqlite3",
                latest_json_path=root / "cal.json",
                sidecar_path=root / "missing-sidecar.json",
                custom_iran_events_path=None,
                fetch_text=_stub_fetch_factory([], counter),
                post_json=_stub_post_factory([], counter),
            )
            mc.run_macro_calendar_cycle(now_epoch=now, **args)
            forced = mc.run_macro_calendar_cycle(now_epoch=now + 60, force=True, **args)
            self.assertEqual(forced["last_cycle"]["mode"], "FULL_REFRESH")
            self.assertEqual(counter["tv"], 2)

    def test_roadmap_structure_and_spotlights(self) -> None:
        now = _utc(2026, 1, 14, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cal.sqlite3"
            store = mc.MacroCalendarStore(db)
            store.init_schema()
            events = mc.generate_official_recurring_events(
                now, custom_iran_events_path=None
            )
            events.append(
                mc.build_calendar_event(
                    country="US",
                    title_en="CPI y/y",
                    event_epoch=_utc(2026, 1, 16, 13, 30),
                    importance="High",
                    forecast=3.2,
                )
            )
            store.upsert_events(events, now)
            store.close()
            weekly = mc.build_weekly_roadmap(db, as_of_epoch=now)
            self.assertGreaterEqual(weekly["red_tier1_count"], 1)
            self.assertEqual(len(weekly["spotlights"]), weekly["red_tier1_count"])
            self.assertTrue(weekly["spotlights"][0]["pre_event_scenarios"])
            monthly = mc.build_monthly_roadmap(db, as_of_epoch=now)
            self.assertEqual(monthly["days_ahead"], 35)
            self.assertTrue(monthly["by_week"])
            self.assertTrue(all("W" in week["week"] for week in monthly["by_week"]))
            self.assertEqual(
                monthly["event_count"],
                monthly["red_tier1_count"] + monthly["orange_tier2_count"],
            )


class DaemonCliTests(unittest.TestCase):
    """``scripts/run_news_intel_daemon.py`` Phase 0B flag parsing."""

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_news_intel_daemon_under_test", NEWS_DAEMON_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_parse_macro_calendar_flags(self) -> None:
        module = self._module()
        args = module.parse_args(
            [
                "--tick",
                "--skip-macro-calendar",
                "--force-macro-calendar",
                "--sniper-only",
                "--macro-calendar-db",
                "/tmp/cal.sqlite3",
                "--macro-calendar-json",
                "/tmp/cal.json",
            ]
        )
        self.assertTrue(args.skip_macro_calendar)
        self.assertTrue(args.force_macro_calendar)
        self.assertTrue(args.sniper_only)
        self.assertEqual(args.macro_calendar_db, "/tmp/cal.sqlite3")
        self.assertEqual(args.macro_calendar_json, "/tmp/cal.json")
        defaults = module.parse_args(["--tick"])
        self.assertFalse(defaults.skip_macro_calendar)
        self.assertFalse(defaults.force_macro_calendar)
        self.assertFalse(defaults.sniper_only)
        self.assertEqual(
            Path(defaults.macro_calendar_db).name, "macro_calendar.sqlite3"
        )
        self.assertEqual(
            Path(defaults.macro_calendar_json).name, "macro_calendar_latest.json"
        )


class SidecarLoaderTests(unittest.TestCase):
    """Fail-open read-only sidecar extraction."""

    def test_loads_sidecar_sections_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sidecar.json"
            payload = _sidecar_payload()
            payload["calendar"] = {
                "events": [{"event_id": "US-CPI-1", "title": "CPI"}]
            }
            payload["iran_domestic"] = {
                "events": [{"event_id": "IR-AUCTION-1"}]
            }
            payload["spotlight_events"] = [{"archetype": "US_CPI"}]
            path.write_text(json.dumps(payload), encoding="utf-8")
            snapshot = mc.load_sidecar_snapshot(path)
            self.assertTrue(snapshot["available"])
            self.assertEqual(len(snapshot["calendar_events"]), 1)
            self.assertEqual(len(snapshot["iran_domestic_events"]), 1)
            self.assertEqual(len(snapshot["spotlight_events"]), 1)
            self.assertEqual(len(snapshot["news_items"]), 1)
            self.assertTrue(snapshot["global_markets"])
            missing = mc.load_sidecar_snapshot(Path(tmp) / "missing.json")
            self.assertFalse(missing["available"])
            self.assertEqual(missing["calendar_events"], [])

    def test_store_only_touches_its_own_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = mc.MacroCalendarStore(root / "macro_calendar.sqlite3")
            store.init_schema()
            store.upsert_events(
                [
                    mc.build_calendar_event(
                        country="US",
                        title_en="CPI y/y",
                        event_epoch=_utc(2026, 1, 16, 13, 30),
                        importance="High",
                    )
                ],
                _utc(2026, 1, 14, 12, 0),
            )
            store.close()
            names = {path.name for path in root.iterdir()}
            self.assertIn("macro_calendar.sqlite3", names)
            for forbidden in (
                "news_intel.sqlite3",
                "signal_bus.sqlite3",
                "scenario_ledger.sqlite3",
                "p2_shadow_ledger.sqlite3",
                "latest-macro-event-intelligence.json",
            ):
                self.assertNotIn(forbidden, names)
            conn = sqlite3.connect(str(root / "macro_calendar.sqlite3"))
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            conn.close()
            self.assertTrue(
                {
                    "macro_calendar_events",
                    "us_equity_watch_snapshots",
                    "macro_calendar_latency_log",
                    "macro_calendar_meta",
                }.issubset(tables)
            )


class GeminiAuditPhase0BRegressionTests(unittest.TestCase):
    """Regressions for the subtle Phase 0B edge cases caught during audit."""

    def test_simultaneous_same_archetype_cpi_subindicators_do_not_collide(self) -> None:
        base = _utc(2026, 2, 12, 13, 30)
        events = [
            mc.build_calendar_event(
                country="US",
                title_en="CPI YoY",
                event_epoch=base,
                importance="High",
                forecast=3.1,
                actual=3.3,
                unit="%",
            ),
            mc.build_calendar_event(
                country="US",
                title_en="Core CPI MoM",
                event_epoch=base,
                importance="High",
                forecast=0.3,
                actual=0.4,
                unit="%",
            ),
        ]
        deduped = mc._assign_canonical_ids(events)
        self.assertEqual(len(deduped), 2)
        self.assertNotEqual(deduped[0]["event_id"], deduped[1]["event_id"])
        with tempfile.TemporaryDirectory() as tmp:
            store = mc.MacroCalendarStore(Path(tmp) / "cal.sqlite3")
            store.init_schema()
            stats = store.upsert_events(deduped, base + 60)
            self.assertEqual(stats["inserted"], 2)
            yoy = store.get_event(deduped[0]["event_id"])
            mom = store.get_event(deduped[1]["event_id"])
            self.assertAlmostEqual(yoy["initial_actual"], 3.3, places=4)
            self.assertAlmostEqual(mom["initial_actual"], 0.4, places=4)
            self.assertEqual(len(yoy["companion_indicators"]), 1)
            self.assertEqual(yoy["companion_indicators"][0]["title_en"], "Core CPI MoM")
            store.close()

    def test_zero_forecast_surprise_and_partial_index_equity_shock(self) -> None:
        base = _utc(2026, 2, 12, 13, 30)
        with tempfile.TemporaryDirectory() as tmp:
            store = mc.MacroCalendarStore(Path(tmp) / "cal.sqlite3")
            store.init_schema()
            ev = mc.build_calendar_event(
                country="US",
                title_en="CPI MoM",
                event_epoch=base,
                importance="High",
                forecast=0.0,
                previous=0.2,
                actual=0.4,
                unit="%",
            )
            store.upsert_events([ev], base + 60)
            saved = store.get_event(ev["event_id"])
            self.assertIsNotNone(saved["surprise_z"])
            self.assertGreater(float(saved["surprise_z"]), 0.0)
            store.close()

        # SPX alone (NDX missing) must still trigger PHASE1_MARGIN_CALL_LIQUIDATION
        partial_markets = {
            "quotes": [
                {"symbol": "SP:SPX", "price": 5000.0, "change_pct_1d": -2.6},
                {"symbol": "CBOE:VIX", "price": 29.0, "change_pct_1d": 12.0},
                {"symbol": "OANDA:XAUUSD", "price": 3000.0, "change_pct_1d": -0.9},
            ]
        }
        watch = mc.evaluate_us_equity_watch(partial_markets, now_epoch=base)
        self.assertEqual(watch["equity_regime_tag"], "PHASE1_MARGIN_CALL_LIQUIDATION")


@unittest.skipUnless(
    importlib.util.find_spec("numpy") is not None,
    "pod orchestrator wiring requires the research venv",
)
class OrchestratorReadOnlyWiringTests(unittest.TestCase):
    """Read-only fail-open macro context -> eval ledger tags / cluster key."""

    ORCHESTRATOR_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_macro_under_test", self.ORCHESTRATOR_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _write_snapshot(self, output_dir: Path, *, as_of: int) -> None:
        output_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": mc.MACRO_CALENDAR_SCHEMA_VERSION,
            "as_of_epoch": as_of,
            "equity_watch": {"equity_regime_tag": "TECH_SHOCK_WATCH"},
            "horizon_shields": {
                "horizons": {
                    "30m": {"shield_mode": "ACTIVE_ABSTAIN_SHIELD"},
                    "60m": {"shield_mode": "HORIZON_SPANS_RED_EVENT"},
                    "240m": {"shield_mode": "CLEAR"},
                },
                "any_active_abstain": True,
                "any_spanning_red": True,
                "active_event_cluster_key": "EVENT:US-US_CPI-20260121",
            },
        }
        (output_dir / mc.DEFAULT_MACRO_CALENDAR_LATEST_JSON.name).write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def test_context_loader_reads_fresh_snapshot_and_expires(self) -> None:
        module = self._module()
        now = _utc(2026, 1, 14, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            self.assertEqual(
                module._load_macro_calendar_eval_context(output_dir, now_epoch=now), {}
            )
            self._write_snapshot(output_dir, as_of=now)
            ctx = module._load_macro_calendar_eval_context(
                output_dir, now_epoch=now + 600
            )
            self.assertEqual(ctx["equity_regime_tag"], "TECH_SHOCK_WATCH")
            self.assertEqual(
                ctx["shield_by_horizon"],
                {
                    "30m": "ACTIVE_ABSTAIN_SHIELD",
                    "60m": "HORIZON_SPANS_RED_EVENT",
                    "240m": "CLEAR",
                },
            )
            self.assertTrue(ctx["any_active_abstain"])
            self.assertEqual(
                ctx["active_event_cluster_key"], "EVENT:US-US_CPI-20260121"
            )
            self.assertEqual(
                module._load_macro_calendar_eval_context(
                    output_dir, now_epoch=now + mc.REGULAR_REFRESH_INTERVAL_SEC * 5
                ),
                {},
            )

    def test_tick_merges_tags_and_event_cluster_key(self) -> None:
        from unittest import mock

        module = self._module()
        tick = _utc(2026, 1, 14, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            self._write_snapshot(output_dir, as_of=tick)
            args = module._parse_args(
                [
                    "--tick",
                    "--tick-epoch",
                    str(tick),
                    "--output-dir",
                    str(output_dir),
                    "--skip-shadow-bubble",
                    "--skip-p2-shadow",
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
                ]
            )
            captured: dict[str, object] = {}

            def fake_cycle(*call_args, **kwargs):
                captured.update(kwargs)
                return {"last_cycle": {"status": "OK"}}

            with mock.patch.object(module, "run_eval_ledger_cycle", fake_cycle):
                summary = module._run_tick(args, output_dir)
            tags = captured.get("tags") or {}
            self.assertEqual(tags.get("equity_regime_tag"), "TECH_SHOCK_WATCH")
            self.assertEqual(
                tags.get("shield_by_horizon"),
                {
                    "30m": "ACTIVE_ABSTAIN_SHIELD",
                    "60m": "HORIZON_SPANS_RED_EVENT",
                    "240m": "CLEAR",
                },
            )
            self.assertTrue(tags.get("pre_event_shield"))
            self.assertEqual(
                captured.get("event_cluster_key"), "EVENT:US-US_CPI-20260121"
            )
            self.assertEqual(
                summary["macro_calendar"]["active_event_cluster_key"],
                "EVENT:US-US_CPI-20260121",
            )
            self.assertTrue(summary["macro_calendar"]["non_binding"])
            # V2/P2 artifacts stay untouched by the calendar context read.
            self.assertFalse(
                (output_dir / module.DEFAULT_V3_EVAL_LATEST_JSON.name).exists()
            )

    def test_context_loader_reevaluates_live_shields_from_db_at_exact_tick(self) -> None:
        module = self._module()
        cpi_epoch = _utc(2026, 1, 21, 13, 30)
        snap_time = cpi_epoch - 2_700  # T-45m: 30m was CLEAR when JSON was written
        tick_time = cpi_epoch - 900    # T-15m: 30m MUST now be ACTIVE_ABSTAIN_SHIELD!
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            output_dir.mkdir(parents=True, exist_ok=True)
            # Write stale-shield JSON from T-45m
            (output_dir / mc.DEFAULT_MACRO_CALENDAR_LATEST_JSON.name).write_text(
                json.dumps(
                    {
                        "schema_version": mc.MACRO_CALENDAR_SCHEMA_VERSION,
                        "as_of_epoch": snap_time,
                        "equity_watch": {"equity_regime_tag": "EQUITY_NORMAL"},
                        "horizon_shields": {
                            "horizons": {"30m": {"shield_mode": "CLEAR"}},
                            "any_active_abstain": False,
                            "any_spanning_red": False,
                            "active_event_cluster_key": None,
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Populate macro_calendar.sqlite3 with the RED_TIER1 CPI event
            with mc.MacroCalendarStore(
                output_dir / mc.DEFAULT_MACRO_CALENDAR_DB.name
            ) as store:
                store.upsert_events(
                    [
                        mc.build_calendar_event(
                            country="US",
                            title_en="CPI YoY",
                            event_epoch=cpi_epoch,
                            importance="High",
                            forecast=3.1,
                        )
                    ],
                    snap_time,
                )
            ctx = module._load_macro_calendar_eval_context(
                output_dir, now_epoch=tick_time
            )
            self.assertTrue(ctx["any_active_abstain"])
            self.assertEqual(ctx["shield_by_horizon"]["30m"], "ACTIVE_ABSTAIN_SHIELD")
            self.assertTrue(
                str(ctx["active_event_cluster_key"] or "").startswith("EVENT:US-")
            )


if __name__ == "__main__":
    unittest.main()
