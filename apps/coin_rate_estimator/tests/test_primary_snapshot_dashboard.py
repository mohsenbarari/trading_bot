from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from live_server import (
    StateStore,
    overlay_primary_snapshot_rates,
    render_input_cards,
    render_input_health_panel,
    render_model_input_audit,
)


INSTRUMENTS = (
    "COIN_IMAM",
    "COIN_BAHAR",
    "COIN_QUARTER_BAHAR",
    "COIN_HALF_BAHAR",
    "COIN_QUARTER_LOW_DATE",
    "COIN_HALF_LOW_DATE",
    "COIN_ONE_GRAM",
)


def snapshot(generated_at: datetime) -> SimpleNamespace:
    rates = []
    for settlement in ("CASH", "TOMORROW"):
        for index, instrument in enumerate(INSTRUMENTS, start=1):
            value = 50_000 + index * 1_000
            rates.append(
                SimpleNamespace(
                    instrument=instrument,
                    settlement=settlement,
                    status="ESTIMATED",
                    value=value,
                    lower_bound=value - 100,
                    upper_bound=value + 100,
                    confidence="HIGH",
                    method="TEST_METHOD",
                    reason_code=None,
                    market_regime="RANGE",
                    anchor_age_seconds=30.0,
                    underlying_source=(
                        "PRIVATE_PAPER_TOMORROW_CASH_BRIDGE"
                        if settlement == "CASH"
                        else "PRIVATE_PHYSICAL_TOMORROW"
                    ),
                )
            )

    def trace(
        component: str,
        point: str,
        unit: str,
        *,
        age: float = 10.0,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            component=component,
            source_codes=(component,),
            occurred_at_utc=generated_at - timedelta(seconds=age),
            available_at_utc=generated_at - timedelta(seconds=age),
            point_value=point,
            mean_value=point,
            unit=unit,
            sample_count=2,
            selection_method="TEST_PRIMARY_INPUT",
            fallback=False,
            freshness="FRESH",
            age_seconds=age,
        )

    inputs = (
        trace(
            "PRIVATE_GOLD_PAPER_NORMAL_TOMORROW",
            "96300000",
            "TOMAN_PER_MESGHAL_750",
        ),
        trace(
            "PRIVATE_GOLD_PHYSICAL_TOMORROW",
            "96150000",
            "TOMAN_PER_MESGHAL_750",
        ),
        trace("USD_HERAT_CASH", "207300", "TOMAN_PER_USD"),
        trace("USD_HERAT_TOMORROW", "208500", "TOMAN_PER_USD"),
        trace("XAUUSD", "4456.03", "USD_PER_TROY_OUNCE"),
        trace("USDT_IRT", "208999", "TOMAN_PER_USDT"),
        trace("SOURCE_INPUT_GROUP_1", "217000", "PROJECT_THOUSAND_TOMAN"),
        trace("SOURCE_INPUT_GROUP_2", "216900", "PROJECT_THOUSAND_TOMAN"),
        trace(
            "SOURCE_INPUT_MELTED_PRIMARY",
            "96150000",
            "TOMAN_PER_MESGHAL_750",
        ),
        trace("SOURCE_INPUT_USD_HERAT", "208500", "TOMAN_PER_USD"),
        trace("SOURCE_INPUT_XAUUSD", "4456.03", "USD_PER_TROY_OUNCE"),
    )
    return SimpleNamespace(
        feed_mode="PRIVATE_PRIMARY",
        status="OK",
        generated_at_utc=generated_at,
        rates=tuple(rates),
        reason_codes=(),
        model_version="coin-rate-engine-v8",
        snapshot_id="a" * 64,
        snapshot_version=42,
        inputs=inputs,
    )


class PrimarySnapshotDashboardTests(unittest.TestCase):
    def test_public_cash_price_is_not_attributed_to_the_private_channel(self) -> None:
        now = datetime(2026, 11, 5, 6, 0, tzinfo=timezone.utc)
        primary = snapshot(now)
        public = SimpleNamespace(
            component="MELTED_PHYSICAL_UNSPECIFIED",
            source_codes=("MELTED_AGGREGATE",),
            occurred_at_utc=now - timedelta(seconds=20),
            available_at_utc=now - timedelta(seconds=19),
            point_value="117300000",
            mean_value="117250000",
            unit="TOMAN_PER_MESGHAL_750",
            sample_count=2,
            selection_method="PHYSICAL_EVENTS_PRESERVED_WEIGHTED_SUMMARY_V1",
            fallback=False,
            freshness="FRESH",
            age_seconds=20,
        )
        primary.inputs += (public,)
        for rate in primary.rates:
            if rate.settlement == "CASH":
                rate.underlying_source = "PUBLIC_PHYSICAL_UNSPECIFIED"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text("{}", encoding="utf-8")
            with patch("live_server.EstimatorSnapshotV2.model_validate", return_value=primary):
                projected = overlay_primary_snapshot_rates(
                    {"settlements": {}}, snapshot_path=path, now_utc=now
                )

        cash = projected["settlements"]["CASH"]["inputs"]["melted_gold"]
        tomorrow = projected["settlements"]["TOMORROW"]["inputs"]["melted_gold"]
        self.assertEqual(cash["point_price"], 117_300_000)
        self.assertEqual(cash["average_price"], 117_250_000)
        self.assertEqual(cash["source_codes"], ["MELTED_AGGREGATE"])
        self.assertEqual(tomorrow["point_price"], 96_150_000)
        self.assertEqual(cash["display_label"], "آب‌شدهٔ انتخاب‌شده")
        card = render_input_cards(projected["settlements"]).split(
            "data-source='melted_gold'", 1
        )[1].split("</article>", 1)[0]
        self.assertIn("آب‌شدهٔ انتخاب‌شده", card)
        self.assertIn("نقدی: آب‌شدهٔ تجمیعی · فیزیکی بدون تسویه", card)
        self.assertIn("فردایی: کانال خصوصی آب‌شده · فیزیکی فردایی", card)
        private_cash = projected["settlements"]["CASH"]["inputs"]["private_gold_paper"]
        private_tomorrow = projected["settlements"]["TOMORROW"]["inputs"]["private_gold_paper"]
        self.assertEqual(private_cash["status"], "NO_DATA")
        self.assertIsNone(private_cash["point_price"])
        self.assertEqual(private_tomorrow["point_price"], 96_300_000)
        self.assertTrue(private_tomorrow["display_only"])
        private_card = render_input_cards(projected["settlements"]).split(
            "data-source='private_gold_paper'", 1
        )[1].split("</article>", 1)[0]
        self.assertIn("۹۶,۳۰۰,۰۰۰ تومان", private_card)
        self.assertNotIn("۱۱۷,۳۰۰,۰۰۰", private_card)
        self.assertNotIn("۹۶,۱۵۰,۰۰۰", private_card)
        self.assertIn("میانگین وزنی دقیقه‌ای", private_card)
        self.assertIn("نقدی: داده‌ای ثبت نشده", private_card)

    def test_stale_private_cash_does_not_borrow_a_fresh_tomorrow_or_public_price(self) -> None:
        now = datetime(2026, 11, 5, 6, 0, tzinfo=timezone.utc)
        primary = snapshot(now)
        tomorrow = next(
            item for item in primary.inputs
            if item.component == "PRIVATE_GOLD_PAPER_NORMAL_TOMORROW"
        )
        stale_cash = SimpleNamespace(**vars(tomorrow))
        stale_cash.component = "PRIVATE_GOLD_PAPER_NORMAL_TODAY"
        stale_cash.point_value = "99000000"
        stale_cash.mean_value = "99000000"
        stale_cash.freshness = "STALE"
        stale_cash.age_seconds = 3600
        primary.inputs += (stale_cash,)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text("{}", encoding="utf-8")
            with patch("live_server.EstimatorSnapshotV2.model_validate", return_value=primary):
                projected = overlay_primary_snapshot_rates(
                    {"settlements": {}}, snapshot_path=path, now_utc=now
                )
        cash = projected["settlements"]["CASH"]["inputs"]["private_gold_paper"]
        self.assertEqual(cash["primary_freshness"], "STALE")
        self.assertEqual(cash["status"], "NO_DATA")
        self.assertIsNone(cash["point_price"])
        self.assertIsNone(cash["average_price"])
        private_card = render_input_cards(projected["settlements"]).split(
            "data-source='private_gold_paper'", 1
        )[1].split("</article>", 1)[0]
        self.assertIn("نقدی: دادهٔ تازه نرسیده؛ آخرین داده", private_card)
        self.assertNotIn("۹۹,۰۰۰,۰۰۰", private_card)

    def test_melted_source_details_preserve_legacy_values_and_escape_labels(self) -> None:
        settlements = {
            "CASH": {"inputs": {"melted_gold": {
                "status": "OBSERVED", "point_price": 113_000_000,
                "average_price": 112_000_000,
                "display_label": "کانال خصوصی آب‌شده",
                "price_source": "<script>public</script>",
            }}},
            "TOMORROW": {"inputs": {"melted_gold": {
                "status": "NO_DATA", "point_price": None,
                "price_source": "کانال خصوصی آب‌شده · کاغذی فردایی",
            }}},
        }
        original = json.dumps(settlements, sort_keys=True)
        card = render_input_cards(settlements).split(
            "data-source='melted_gold'", 1
        )[1].split("</article>", 1)[0]
        self.assertIn("آب‌شدهٔ انتخاب‌شده", card)
        self.assertIn("&lt;script&gt;public&lt;/script&gt;", card)
        self.assertNotIn("<script>", card)
        self.assertEqual(json.dumps(settlements, sort_keys=True), original)

    def test_projects_complete_fresh_primary_grid(self) -> None:
        now = datetime(2026, 8, 31, 8, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text(json.dumps({"snapshot": {}}), encoding="utf-8")
            with patch(
                "live_server.EstimatorSnapshotV2.model_validate",
                return_value=snapshot(now - timedelta(seconds=5)),
            ):
                projected = overlay_primary_snapshot_rates(
                    {"service_status": "INPUT_CRITICAL", "settlements": {}},
                    snapshot_path=path,
                    now_utc=now,
                )

        self.assertEqual(projected["service_status"], "RUNNING")
        self.assertEqual(projected["input_health"]["status"], "HEALTHY")
        self.assertEqual(len(projected["settlements"]["CASH"]["rates"]), 7)
        self.assertEqual(len(projected["settlements"]["TOMORROW"]["rates"]), 7)
        imam = projected["settlements"]["CASH"]["rates"][0]
        self.assertEqual(imam["commodity_name"], "امام")
        self.assertEqual(imam["estimated_project_price"], 51_000)
        self.assertEqual(imam["estimated_price_toman"], 51_000_000)
        cash_inputs = projected["settlements"]["CASH"]["inputs"]
        tomorrow_inputs = projected["settlements"]["TOMORROW"]["inputs"]
        self.assertEqual(cash_inputs["melted_gold"]["point_price"], 96_300_000)
        self.assertEqual(tomorrow_inputs["melted_gold"]["point_price"], 96_150_000)
        self.assertEqual(cash_inputs["usd"]["point_price"], 207_300)
        self.assertEqual(tomorrow_inputs["usd"]["point_price"], 208_500)
        self.assertEqual(cash_inputs["xauusd"]["point_price"], 4456.03)
        self.assertFalse(cash_inputs["xauusd"]["is_proxy"])
        self.assertEqual(
            projected["input_health"]["collectors"]["private_gold_primary"]["status"],
            "HEALTHY",
        )
        self.assertEqual(
            projected["input_health"]["model_inputs"]["usd"]["settlements"],
            {"CASH": "OBSERVED", "TOMORROW": "OBSERVED"},
        )
        input_html = render_input_cards(projected["settlements"])
        audit_html = render_model_input_audit(projected["settlements"])
        health_html = render_input_health_panel(projected["input_health"])
        self.assertIn("کانال خصوصی آب‌شده", input_html)
        self.assertIn("اونس جهانی مستقیم", input_html)
        self.assertIn("اونس جهانی مستقیم", audit_html)
        self.assertNotIn("پراکسی اونس جهانی", input_html + audit_html)
        self.assertNotIn("UNKNOWN", health_html)

    def test_stale_primary_input_is_visible_as_stale_but_not_as_active_value(self) -> None:
        now = datetime(2026, 8, 31, 8, 0, tzinfo=timezone.utc)
        primary = snapshot(now - timedelta(seconds=5))
        tomorrow_herat = next(
            item for item in primary.inputs if item.component == "USD_HERAT_TOMORROW"
        )
        tomorrow_herat.freshness = "STALE"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text("{}", encoding="utf-8")
            with patch(
                "live_server.EstimatorSnapshotV2.model_validate",
                return_value=primary,
            ):
                projected = overlay_primary_snapshot_rates(
                    {"settlements": {}}, snapshot_path=path, now_utc=now
                )

        tomorrow = projected["settlements"]["TOMORROW"]["inputs"]["usd"]
        self.assertEqual(tomorrow["status"], "NO_DATA")
        self.assertIsNone(tomorrow["point_price"])
        self.assertEqual(
            projected["input_health"]["model_inputs"]["usd"]["settlements"]["TOMORROW"],
            "STALE",
        )

    def test_stale_snapshot_fails_closed_to_existing_state(self) -> None:
        now = datetime(2026, 8, 31, 8, 0, tzinfo=timezone.utc)
        existing = {"service_status": "INPUT_CRITICAL", "settlements": {}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text("{}", encoding="utf-8")
            with patch(
                "live_server.EstimatorSnapshotV2.model_validate",
                return_value=snapshot(now - timedelta(minutes=4)),
            ):
                projected = overlay_primary_snapshot_rates(
                    existing,
                    snapshot_path=path,
                    now_utc=now,
                )
        self.assertEqual(projected, existing)

    def test_state_store_reads_primary_snapshot_at_request_time(self) -> None:
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            path.write_text("{}", encoding="utf-8")
            store = StateStore(primary_snapshot_path=path)
            with patch(
                "live_server.EstimatorSnapshotV2.model_validate",
                return_value=snapshot(now),
            ):
                self.assertEqual(store.get()["service_status"], "RUNNING")

    def test_extended_day_after_tomorrow_sidecar_renders_third_column_and_gracefully_skips_when_absent(self) -> None:
        now = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
        from live_server import render_combined_rate_rows

        with tempfile.TemporaryDirectory() as directory:
            snap_path = Path(directory) / "latest-estimator-snapshot.json"
            snap_path.write_text("{}", encoding="utf-8")
            with patch(
                "live_server.EstimatorSnapshotV2.model_validate",
                return_value=snapshot(now),
            ):
                projected_absent = overlay_primary_snapshot_rates(
                    {"settlements": {}},
                    snapshot_path=snap_path,
                    now_utc=now,
                )
            self.assertNotIn("DAY_AFTER_TOMORROW", projected_absent["settlements"])

            ext_path = Path(directory) / "extended-estimator-rates.json"
            ext_doc = {
                "schema_version": "extended_estimator_rates/v1",
                "generated_at_utc": now.isoformat().replace("+00:00", "Z"),
                "snapshot_version": 42,
                "feed_mode": "PRIVATE_PRIMARY",
                "model_version": "coin-rate-engine-v10",
                "settlements": ["DAY_AFTER_TOMORROW"],
                "market_regime": "RANGE",
                "rates": [
                    {
                        "instrument": instrument,
                        "commodity_code": instrument.removeprefix("COIN_"),
                        "settlement": "DAY_AFTER_TOMORROW",
                        "status": "ESTIMATED",
                        "value": str(250_000 + idx),
                        "lower_bound": str(249_000 + idx),
                        "upper_bound": str(251_000 + idx),
                        "confidence": "MEDIUM",
                        "method": "CROSS_SETTLEMENT_TOMORROW_TO_DAY_AFTER_CARRY_BRIDGE",
                        "reason_code": None,
                        "underlying_source": "PRIVATE_PHYSICAL_DAY_AFTER_TOMORROW",
                        "underlying_age_seconds": 12.0,
                        "anchor_age_seconds": 45.0,
                        "market_regime": "RANGE",
                    }
                    for idx, instrument in enumerate(INSTRUMENTS, start=1)
                ],
                "melted_input": {
                    "point_price": 108_250_000.0,
                    "latest_event_utc": now.isoformat().replace("+00:00", "Z"),
                    "sample_count": 3,
                    "underlying_source": "PRIVATE_PHYSICAL_DAY_AFTER_TOMORROW",
                    "underlying_age_seconds": 12.0,
                },
            }
            ext_path.write_text(json.dumps(ext_doc), encoding="utf-8")
            with patch(
                "live_server.EstimatorSnapshotV2.model_validate",
                return_value=snapshot(now),
            ):
                projected_dat = overlay_primary_snapshot_rates(
                    {"settlements": {}},
                    snapshot_path=snap_path,
                    now_utc=now,
                )
            self.assertIn("DAY_AFTER_TOMORROW", projected_dat["settlements"])
            self.assertEqual(
                projected_dat["settlements"]["DAY_AFTER_TOMORROW"]["rates"][0]["estimated_project_price"],
                250_001,
            )
            from live_server import render_combined_rate_rows

            table_html = render_combined_rate_rows(projected_dat["settlements"], include_day_after=True)
            self.assertIn("rate-cell day-after", table_html)
            self.assertIn("۲۵۰,۰۰۱", table_html)
            card_html = render_input_cards(projected_dat["settlements"])
            self.assertIn("پس‌فردایی", card_html)
            self.assertIn("۱۰۸,۲۵۰,۰۰۰", card_html)


if __name__ == "__main__":
    unittest.main()
