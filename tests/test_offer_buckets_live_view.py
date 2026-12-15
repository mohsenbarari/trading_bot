"""Unit tests for the temporary live 10-bucket Layer-2 offer inspector."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from core.market_intelligence.offer_buckets_live_view import (
    load_offer_buckets_live_payload,
    render_offer_buckets_live_page,
)


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _create_mock_market_db(path: Path, now_epoch: int) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE market_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key BLOB,
                source_code TEXT,
                source_family TEXT,
                event_time_utc TEXT,
                available_at_utc TEXT,
                tehran_datetime TEXT,
                instrument TEXT,
                market_label TEXT,
                settlement_term TEXT,
                trade_form TEXT,
                event_type TEXT,
                side TEXT,
                price_num REAL,
                quantity_num REAL,
                quality_state TEXT,
                is_conditional INTEGER,
                attributes_json TEXT
            );
            CREATE INDEX idx_market_observations_source_available
                ON market_observations(source_code, available_at_utc);
            """
        )

        rows = [
            # 1) PRIMARY BUY 108,400,000
            (
                b"k1", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 120), _iso(now_epoch - 119), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "BUY",
                108_400_000.0, 2.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 101, "fact_revision": 1, "transfer_fact_id": "f-buy-1"}),
            ),
            # 2) PRIMARY SELL 108,500,000 -> OPEN
            (
                b"k2", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 100), _iso(now_epoch - 99), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "SELL",
                108_500_000.0, 1.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 102, "fact_revision": 1, "transfer_fact_id": "f-sell-1"}),
            ),
            # 3) PRIMARY BUY 108,500,000 -> LOCK + ADVANCE (BID_LED)
            (
                b"k3", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 80), _iso(now_epoch - 79), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "BUY",
                108_500_000.0, 1.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 103, "fact_revision": 1, "transfer_fact_id": "f-buy-2"}),
            ),
            # 4) PRIMARY BUY 108,550,000 -> CROSS + ADVANCE
            (
                b"k4", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 60), _iso(now_epoch - 59), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "BUY",
                108_550_000.0, 3.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 104, "fact_revision": 1, "transfer_fact_id": "f-buy-3"}),
            ),
            # 5) DUPLICATE (exact same economic + delivery key as #4)
            (
                b"k5", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 60), _iso(now_epoch - 58), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "BUY",
                108_550_000.0, 3.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 104, "fact_revision": 1, "transfer_fact_id": "f-buy-3"}),
            ),
            # 6) SECONDARY PHYSICAL TOMORROW
            (
                b"k6", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 50), _iso(now_epoch - 49), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PHYSICAL",
                "TOMORROW", "PHYSICAL", "OFFER", "SELL",
                107_900_000.0, 1.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 105, "fact_revision": 1, "transfer_fact_id": "f-sec-1"}),
            ),
            # 7) CONDITIONAL
            (
                b"k7", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 40), _iso(now_epoch - 39), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_REVERSE",
                "TOMORROW", "PAPER_REVERSE", "OFFER", "SELL",
                108_100_000.0, 1.0, "ELIGIBLE", 1,
                json.dumps({"delivery_sequence": 106, "fact_revision": 1, "transfer_fact_id": "f-cond-1"}),
            ),
            # 8) QUARANTINE via upstream quality_reason_codes
            (
                b"k8", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 35), _iso(now_epoch - 34), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PHYSICAL",
                "TOMORROW", "PHYSICAL", "OFFER", "SELL",
                108_000_000.0, 1.0, "REJECTED", 0,
                json.dumps({
                    "delivery_sequence": 107,
                    "fact_revision": 1,
                    "quality_reason_codes": ["PRICE_OUTLIER_QUARANTINED"],
                    "transfer_fact_id": "f-q-1",
                }),
            ),
            # 9) REJECTED via upstream quality_state != ELIGIBLE without quarantine
            (
                b"k9", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 30), _iso(now_epoch - 29), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "BUY",
                108_200_000.0, 1.0, "REJECTED", 0,
                json.dumps({
                    "delivery_sequence": 108,
                    "fact_revision": 1,
                    "quality_reason_codes": ["PARSE_AMBIGUOUS"],
                    "transfer_fact_id": "f-rej-1",
                }),
            ),
            # 10) INVALID (zero price)
            (
                b"k10", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 25), _iso(now_epoch - 24), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "SELL",
                0.0, 1.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 109, "fact_revision": 1, "transfer_fact_id": "f-inv-1"}),
            ),
            # 11) EXECUTION
            (
                b"k11", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 20), _iso(now_epoch - 19), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "TRADE", "BUY",
                108_550_000.0, 1.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 110, "fact_revision": 1, "transfer_fact_id": "f-exec-1"}),
            ),
            # 12) BALANCE
            (
                b"k12", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 15), _iso(now_epoch - 14), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "BALANCE", "",
                108_550_000.0, 1.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 111, "fact_revision": 1, "transfer_fact_id": "f-bal-1"}),
            ),
            # 13) PENDING (available_at_utc in the future relative to now_epoch)
            (
                b"k13", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch + 10), _iso(now_epoch + 15), "",
                "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_PAPER_NORMAL",
                "TOMORROW", "PAPER_NORMAL", "OFFER", "BUY",
                108_600_000.0, 1.0, "ELIGIBLE", 0,
                json.dumps({"delivery_sequence": 112, "fact_revision": 1, "transfer_fact_id": "f-pend-1"}),
            ),
            # 14) Non-melted instrument ignored
            (
                b"k14", "PRIVATE_GOLD_CHANNEL", "TELEGRAM_PRIVATE",
                _iso(now_epoch - 10), _iso(now_epoch - 9), "",
                "COIN_IMAM", "COIN_IMAM",
                "CASH", "PHYSICAL", "QUOTE", "MID",
                55_000_000.0, 1.0, "ELIGIBLE", 0,
                "{}",
            ),
        ]
        conn.executemany(
            """
            INSERT INTO market_observations (
                event_key, source_code, source_family, event_time_utc, available_at_utc,
                tehran_datetime, instrument, market_label, settlement_term, trade_form,
                event_type, side, price_num, quantity_num, quality_state, is_conditional,
                attributes_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


class OfferBucketsLiveViewTests(unittest.TestCase):
    def test_all_ten_buckets_accounting_and_3x3_relations(self) -> None:
        now_ts = int(datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "market.sqlite3"
            _create_mock_market_db(db_path, now_ts)

            payload = load_offer_buckets_live_payload(
                db_path,
                window_minutes=15,
                bucket="ALL",
                side="ALL",
                limit=50,
                now_epoch=now_ts,
                raw_text_loader=lambda ids: {
                    "f-buy-3": "108,550,000 خرید فردایی 3 تا <script>alert(1)</script>",
                    "f-q-1": "108,000,000 فروش فیزیکی 1 تا",
                },
            )
            self.assertTrue(payload["available"])
            self.assertTrue(payload["accounting_ok"])
            self.assertEqual(payload["total_received"], 13)
            self.assertEqual(payload["raw_text_matched"], 3)
            by_bucket_price = {(it["bucket"], it["price_toman"]): it for it in payload["items"]}
            self.assertIn("خرید فردایی", by_bucket_price[("PRIMARY", 108_550_000.0)]["raw_text"])
            self.assertIn("خرید فردایی", by_bucket_price[("DUPLICATE", 108_550_000.0)]["raw_text"])
            self.assertEqual(
                by_bucket_price[("QUARANTINE", 108_000_000.0)]["raw_text"],
                "108,000,000 فروش فیزیکی 1 تا",
            )

            counts = {b["key"]: b["count"] for b in payload["buckets"]}
            self.assertEqual(
                counts,
                {
                    "PRIMARY": 4,
                    "SECONDARY": 1,
                    "CONDITIONAL": 1,
                    "INVALID": 1,
                    "REJECTED": 1,
                    "DUPLICATE": 1,
                    "BALANCE": 1,
                    "EXECUTION": 1,
                    "QUARANTINE": 1,
                    "PENDING": 1,
                },
            )

            rel = payload["relation_summary"]
            self.assertEqual(rel["primary_count"], 4)
            self.assertEqual(rel["latest_buy_toman"], 108_550_000.0)
            self.assertEqual(rel["latest_sell_toman"], 108_500_000.0)
            self.assertEqual(rel["spread_toman"], -50_000.0)
            self.assertEqual(rel["state_code"], "CROSS")
            self.assertEqual(rel["motion_code"], "ADVANCE")
            self.assertEqual(rel["driver_code"], "BID_LED")
            self.assertIn("CROSS_ADVANCE", rel["grid_counts"])

            # Filter by QUARANTINE
            q_only = load_offer_buckets_live_payload(
                db_path,
                window_minutes=15,
                bucket="QUARANTINE",
                side="ALL",
                now_epoch=now_ts,
            )
            self.assertEqual(len(q_only["items"]), 1)
            self.assertEqual(q_only["items"][0]["bucket"], "QUARANTINE")

            # Filter by PRIMARY + BUY (newest first)
            p_buy = load_offer_buckets_live_payload(
                db_path,
                window_minutes=15,
                bucket="PRIMARY",
                side="BUY",
                now_epoch=now_ts,
            )
            self.assertEqual(len(p_buy["items"]), 3)
            self.assertEqual(p_buy["items"][0]["price_toman"], 108_550_000.0)

            page = render_offer_buckets_live_page(
                "/rates/offer-buckets-live/data.json", payload, home_url="/rates/pod-scenarios"
            )
            self.assertIn("نمایش زنده سبدهای ۱۰گانه آفرهای آبشده (صفحه موقت)", page)
            self.assertIn("پیام خام تلگرام", page)
            self.assertEqual(page.count("</script>"), 1)
            self.assertIn("<\\/script>", page)

            node = shutil.which("node")
            if node:
                script = page.split("<script>", 1)[1].split("</script>", 1)[0]
                js_path = Path(tmp) / "buckets.js"
                js_path.write_text(script, encoding="utf-8")
                res = subprocess.run(
                    [node, "--check", str(js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_missing_db_fails_open(self) -> None:
        payload = load_offer_buckets_live_payload(Path("/tmp/does-not-exist-market.sqlite3"))
        self.assertFalse(payload["available"])
        self.assertEqual(payload["total_received"], 0)
        self.assertTrue(payload["accounting_ok"])


if __name__ == "__main__":
    unittest.main()
