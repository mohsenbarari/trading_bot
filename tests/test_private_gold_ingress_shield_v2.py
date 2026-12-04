"""Replay of the 2026-12-04 ``+1,000,000`` typo wave and the V2 ingress shield.

Every fixture here is synthetic but follows the live timeline second by second:
a 28-minute lull, four noisy reopen quotes, a twelve-quote copycat wave on both
sides of one submarket, and then the channel's own correction back down.  No
test skips: a skipped guard is a silently advertising typo.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence import herat_gold_chart_engine as engine  # noqa: E402
from core.market_intelligence.market_contracts import (  # noqa: E402
    MarketObservation,
    derive_event_key,
)
from core.market_intelligence.market_store import (  # noqa: E402
    connect_market_store,
    initialize_market_store,
    upsert_observation,
)
from core.market_intelligence.private_gold import (  # noqa: E402
    PRIVATE_GOLD_SOURCE_CODE,
    PrivateGoldOfferInput,
    ingest_private_gold_offer,
    private_gold_observations,
    refresh_private_gold_paper_minutes,
)
from core.market_intelligence.private_gold_factor_features import (  # noqa: E402
    ExternalQuoteTick,
    ScrubbedOfferTick,
    build_causal_bar_dataset,
)
from core.market_intelligence.private_gold_live_intelligence import (  # noqa: E402
    LivePrivateGoldIntelligenceEngine,
    despike_million_offset_offers,
)


UTC = timezone.utc
# 2026-12-04 16:24Z: the last quiet minute before the 28-minute lull.
INCIDENT_START = datetime(2026, 12, 4, 16, 24, tzinfo=UTC)
# 16:54:06Z: the first quote after that lull.
REOPEN_MOMENT = INCIDENT_START + timedelta(minutes=30, seconds=6)
PAPER_TOMAN = 114_300_000
PAPER_HIGH_TOMAN = 114_350_000
PHYSICAL_TOMAN = 113_500_000
AGGREGATE_TOMAN = 114_250_000

# Promoted ingress policies exist in production.  ``PAPER_NORMAL TOMORROW`` is
# the zero-spread anchor; the physical book carries the modeled carry.
INGRESS_POLICY: dict[str, object] = {
    "schema_version": "private_gold_ingress_submarket_policy/v1",
    "submarkets": {
        "PAPER_NORMAL_TOMORROW": {
            "expected_spread_bps": 0.0,
            "anomaly_floor_toman": 420_000,
            "quarantine_floor_toman": 580_000,
            "model_mad_floor_toman": 45_000,
        },
        "PHYSICAL_TOMORROW": {
            "expected_spread_bps": 60.0,
            "anomaly_floor_toman": 400_000,
            "quarantine_floor_toman": 560_000,
            "model_mad_floor_toman": 45_000,
        },
    },
}

# The self-healing arithmetic stays exact with only the zero-spread anchor.
SELF_HEAL_POLICY: dict[str, object] = {
    "schema_version": "private_gold_ingress_submarket_policy/v1",
    "submarkets": {
        "PAPER_NORMAL_TOMORROW": {
            "expected_spread_bps": 0.0,
            "anomaly_floor_toman": 420_000,
            "quarantine_floor_toman": 580_000,
            "model_mad_floor_toman": 45_000,
        },
    },
}


# (offset_seconds, side, price): the four noisy reopen quotes of the incident.
REOPEN_QUOTES: tuple[tuple[int, str, int], ...] = (
    (0, "SELL", 114_350_000),
    (14, "BUY", 114_800_000),
    (27, "SELL", 114_330_000),
    (40, "BUY", 114_200_000),
)

# (offset_seconds, side, price): the twelve copycat quotes, both sides.
COPYCAT_QUOTES: tuple[tuple[int, str, int], ...] = (
    (45, "SELL", 115_100_000),
    (58, "BUY", 115_200_000),
    (74, "SELL", 115_350_000),
    (90, "BUY", 115_250_000),
    (106, "SELL", 115_300_000),
    (122, "BUY", 115_200_000),
    (138, "SELL", 115_100_000),
    (154, "BUY", 115_350_000),
    (170, "SELL", 115_250_000),
    (186, "BUY", 115_300_000),
    (209, "SELL", 115_200_000),
    (231, "BUY", 115_100_000),
)

# (offset_seconds, side, price): ``16:58:04Z`` onwards, the channel fixes itself.
CORRECTION_QUOTES: tuple[tuple[int, str, int], ...] = (
    (238, "SELL", 114_350_000),
    (314, "BUY", 114_200_000),
    (480, "SELL", 114_050_000),
    (894, "BUY", 114_300_000),
    (1_734, "SELL", 114_150_000),
    (3_174, "BUY", 114_050_000),
)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _toman(value: int) -> str:
    return f"{int(value):,}"


def _paper_sell(value: int) -> str:
    return f"{_toman(value)} فروش 5 تا با حواله"


def _paper_buy(value: int) -> str:
    return f"{_toman(value)} خرید 5 تا با حواله"


def _physical(value: int) -> str:
    return f"{_toman(value)} فروش 5 تا بی حواله"


def _public_observation(
    key: str,
    moment: datetime,
    *,
    instrument: str = "MELTED_GOLD_AGGREGATE",
    price: int,
) -> MarketObservation:
    """One public melted-gold aggregate quote from ``MELTED_AGGREGATE``."""

    return MarketObservation(
        event_key=derive_event_key("ingress-shield-v2-public", key),
        source_code="MELTED_AGGREGATE",
        source_family="TELEGRAM_PUBLIC",
        event_time_utc=_iso(moment),
        available_at_utc=_iso(moment + timedelta(seconds=2)),
        instrument=instrument,
        market_label="EXTERNAL_REFERENCE",
        settlement_term="UNKNOWN",
        trade_form="UNKNOWN",
        event_type="QUOTE",
        side="MID",
        price=price,
        price_unit="TOMAN_PER_MESGHAL_750",
        currency="TOMAN",
        parse_confidence=0.99,
        parser_version="ingress-shield-v2-test",
        quality_state="ELIGIBLE",
        quality_policy_version="ingress-shield-v2-test",
        is_conditional=False,
        attributes={"quote_kind": "MID"},
    )


def _private_observation(
    key: str,
    moment: datetime,
    *,
    price: int,
    side: str = "SELL",
    trade_form: str = "PAPER_NORMAL",
    settlement: str = "TOMORROW",
    attributes: dict | None = None,
) -> MarketObservation:
    """One stored private-channel offer, rewritten or untouched by the guard."""

    return MarketObservation(
        event_key=derive_event_key("ingress-shield-v2-private", key),
        source_code=PRIVATE_GOLD_SOURCE_CODE,
        source_family="TELEGRAM_PRIVATE",
        event_time_utc=_iso(moment),
        available_at_utc=_iso(moment + timedelta(seconds=1)),
        instrument="MELTED_GOLD_PRIVATE",
        market_label=(
            "PRIVATE_GOLD_PHYSICAL" if trade_form == "PHYSICAL" else "PRIVATE_GOLD_PAPER_NORMAL"
        ),
        settlement_term=settlement,
        trade_form=trade_form,
        event_type="OFFER",
        side=side,
        price=price,
        price_unit="TOMAN_PER_MESGHAL_750",
        currency="TOMAN",
        quantity=5,
        quantity_unit="LOT_COUNT",
        parse_confidence=0.98,
        parser_version="ingress-shield-v2-test",
        quality_state="ELIGIBLE",
        quality_policy_version="ingress-shield-v2-test",
        is_conditional=False,
        attributes=attributes or {"conditional_reason": "NONE"},
    )


class MarketStoreTestCase(unittest.TestCase):
    """Isolated market store inside the repository (never ``/tmp``)."""

    def setUp(self) -> None:
        self.root = Path(
            tempfile.mkdtemp(prefix="ingress-shield-v2-", dir=str(REPO_ROOT))
        )
        self.addCleanup(shutil.rmtree, self.root, True)
        self.connection = connect_market_store(self.root / "market.sqlite3")
        initialize_market_store(self.connection)
        self.addCleanup(self.connection.close)

    def seed(self, *observations: MarketObservation) -> None:
        for observation in observations:
            upsert_observation(self.connection, observation)
        self.connection.commit()

    def ingest(
        self,
        key: str,
        moment: datetime,
        text: str,
        *,
        ingress_policy: dict | None = None,
    ) -> None:
        source = PrivateGoldOfferInput(
            source_event_id=key,
            published_at_utc=_iso(moment),
            available_at_utc=_iso(moment + timedelta(seconds=1)),
            text=text,
        )
        ingest_private_gold_offer(
            self.connection, source, ingress_policy=ingress_policy
        )
        self.connection.commit()

    def trusted(self, key: str, moment: datetime, text: str) -> None:
        """Store one observation exactly as an accepted quote would be stored."""

        source = PrivateGoldOfferInput(
            source_event_id=key,
            published_at_utc=_iso(moment),
            available_at_utc=_iso(moment + timedelta(seconds=1)),
            text=text,
        )
        for item in private_gold_observations(source):
            upsert_observation(self.connection, item)
        self.connection.commit()

    def offer_row(self, moment: datetime):
        row = self.connection.execute(
            """
            SELECT price_num, quality_state, is_conditional, attributes_json, side,
                   trade_form, settlement_term
            FROM market_observations
            WHERE source_code = ? AND event_type = 'OFFER' AND event_time_utc = ?
              AND trade_form = 'PAPER_NORMAL'
            """,
            (PRIVATE_GOLD_SOURCE_CODE, _iso(moment)),
        ).fetchone()
        self.assertIsNotNone(row, f"missing offer at {_iso(moment)}")
        return row

    def attributes(self, moment: datetime) -> dict:
        return json.loads(self.offer_row(moment)["attributes_json"])


class IncidentReplayTests(MarketStoreTestCase):
    """The exact ``2026-12-04 16:25Z -> 17:17Z`` live incident."""

    def setUp(self) -> None:
        super().setUp()
        self._replay_quiet_book()
        self._replay_reopen_and_copycats()
        self._replay_channel_correction()

    def _replay_quiet_book(self) -> None:
        self.ingest(
            "quiet-sell-a",
            INCIDENT_START + timedelta(seconds=10),
            _paper_sell(PAPER_TOMAN),
        )
        self.ingest(
            "quiet-buy-a",
            INCIDENT_START + timedelta(seconds=40),
            _paper_buy(PAPER_HIGH_TOMAN),
        )
        self.ingest(
            "quiet-sell-b",
            INCIDENT_START + timedelta(minutes=1, seconds=10),
            _paper_sell(114_330_000),
        )
        self.ingest(
            "quiet-buy-b",
            INCIDENT_START + timedelta(minutes=1, seconds=41),
            _paper_buy(PAPER_TOMAN),
        )
        self.ingest(
            "quiet-physical",
            INCIDENT_START + timedelta(seconds=20),
            _physical(PHYSICAL_TOMAN),
        )
        self.seed(
            _public_observation(
                "quiet-aggregate",
                INCIDENT_START + timedelta(minutes=1),
                price=AGGREGATE_TOMAN,
            )
        )

    def _replay_reopen_and_copycats(self) -> None:
        for index, (offset, side, price) in enumerate(REOPEN_QUOTES):
            text = _paper_sell(price) if side == "SELL" else _paper_buy(price)
            self.ingest(
                f"reopen-{index}", REOPEN_MOMENT + timedelta(seconds=offset), text
            )
        # The physical book and the public aggregate never follow the wave.
        for index, (offset, price) in enumerate(
            ((70, 113_400_000), (140, 113_350_000), (210, 113_450_000))
        ):
            self.ingest(
                f"wave-physical-{index}",
                REOPEN_MOMENT + timedelta(seconds=offset),
                _physical(price),
            )
        for index, offset in enumerate((57, 147, 222)):
            self.seed(
                _public_observation(
                    f"wave-aggregate-{index}",
                    REOPEN_MOMENT + timedelta(seconds=offset),
                    price=114_300_000,
                )
            )
        for index, (offset, side, price) in enumerate(COPYCAT_QUOTES):
            text = _paper_sell(price) if side == "SELL" else _paper_buy(price)
            self.ingest(
                f"copycat-{index}", REOPEN_MOMENT + timedelta(seconds=offset), text
            )

    def _replay_channel_correction(self) -> None:
        for index, (offset, side, price) in enumerate(CORRECTION_QUOTES):
            text = _paper_sell(price) if side == "SELL" else _paper_buy(price)
            self.ingest(
                f"correction-{index}",
                REOPEN_MOMENT + timedelta(seconds=offset),
                text,
            )

    def test_copycat_wave_is_repaired_by_exactly_one_million(self) -> None:
        for index, (offset, _side, price) in enumerate(COPYCAT_QUOTES):
            moment = REOPEN_MOMENT + timedelta(seconds=offset)
            row = self.offer_row(moment)
            attributes = self.attributes(moment)
            self.assertEqual(row["quality_state"], "ELIGIBLE", f"copycat-{index}")
            self.assertEqual(
                attributes.get("price_sanity_action"),
                "CORRECTED_MILLION_OFFSET",
                f"copycat-{index} at {price}",
            )
            self.assertEqual(attributes.get("quoted_headline_price_toman"), price)
            self.assertEqual(attributes.get("price_offset_toman"), 1_000_000)
            self.assertGreaterEqual(row["price_num"], 114_100_000.0)
            self.assertLessEqual(row["price_num"], PAPER_HIGH_TOMAN)

    def test_paper_minutes_never_reach_the_poisoned_level(self) -> None:
        minutes = [
            str(row["minute"])
            for row in self.connection.execute(
                """
                SELECT DISTINCT substr(event_time_utc, 1, 16) AS minute
                FROM market_observations
                WHERE source_code = ? AND trade_form = 'PAPER_NORMAL'
                  AND settlement_term = 'TOMORROW'
                ORDER BY minute
                """,
                (PRIVATE_GOLD_SOURCE_CODE,),
            )
        ]
        written = refresh_private_gold_paper_minutes(
            self.connection,
            minute_books=tuple(
                ("TOMORROW", "NORMAL", f"{minute}:00Z") for minute in minutes
            ),
            available_at_utc=REOPEN_MOMENT + timedelta(hours=1),
        )
        self.assertTrue(written)
        wave_minutes = {
            _iso(REOPEN_MOMENT + timedelta(minutes=index))[:16]
            for index in range(5)
        }
        rows = self.connection.execute(
            """
            SELECT event_time_utc, price_num FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_PAPER_MINUTE'
              AND trade_form = 'PAPER_NORMAL' AND settlement_term = 'TOMORROW'
            """
        ).fetchall()
        self.assertTrue(rows)
        for row in rows:
            # No minute may ever reach the poisoned ``115.3M`` level.
            self.assertLess(row["price_num"], 115_000_000.0)
            self.assertGreaterEqual(row["price_num"], 114_000_000.0)
            if str(row["event_time_utc"])[:16] in wave_minutes:
                self.assertGreaterEqual(row["price_num"], 114_100_000.0)
                self.assertLessEqual(row["price_num"], 114_500_000.0)

    def test_channel_correction_is_never_rewritten_upwards(self) -> None:
        for index, (offset, _side, price) in enumerate(CORRECTION_QUOTES):
            moment = REOPEN_MOMENT + timedelta(seconds=offset)
            row = self.offer_row(moment)
            self.assertEqual(row["quality_state"], "ELIGIBLE", f"correction-{index}")
            self.assertEqual(row["price_num"], float(price), f"correction-{index}")
            self.assertNotIn(
                "price_sanity_action",
                self.attributes(moment),
                f"correction-{index} must never be rewritten",
            )

    def test_no_quote_is_rejected_during_the_whole_replay(self) -> None:
        rejected = self.connection.execute(
            """
            SELECT COUNT(*) FROM market_observations
            WHERE source_code = ? AND quality_state = 'REJECTED'
            """,
            (PRIVATE_GOLD_SOURCE_CODE,),
        ).fetchone()[0]
        self.assertEqual(int(rejected), 0)

    def test_physical_book_is_never_touched_by_the_paper_wave(self) -> None:
        rows = self.connection.execute(
            """
            SELECT price_num, quality_state, attributes_json
            FROM market_observations
            WHERE source_code = ? AND trade_form = 'PHYSICAL'
            """,
            (PRIVATE_GOLD_SOURCE_CODE,),
        ).fetchall()
        self.assertEqual(len(rows), 4)
        for row in rows:
            self.assertEqual(row["quality_state"], "ELIGIBLE")
            self.assertNotIn("price_sanity_action", json.loads(row["attributes_json"]))
            self.assertLessEqual(row["price_num"], 114_000_000.0)


class PoisonedStoreSelfHealingTests(MarketStoreTestCase):
    """Fifteen already-rewritten rows must never poison the next quote."""

    def setUp(self) -> None:
        super().setUp()
        for index in range(15):
            self.seed(
                _private_observation(
                    f"poisoned-{index}",
                    INCIDENT_START + timedelta(minutes=index),
                    price=115_300_000,
                    side="BUY" if index % 2 else "SELL",
                    attributes={
                        "conditional_reason": "NONE",
                        "price_sanity_action": "CORRECTED_MILLION_OFFSET",
                        "quoted_headline_price_toman": 114_300_000,
                        "price_offset_toman": 1_000_000,
                    },
                )
            )
        for index, moment in enumerate(
            (
                INCIDENT_START + timedelta(minutes=13),
                INCIDENT_START + timedelta(minutes=14),
            )
        ):
            self.seed(
                _public_observation(
                    f"heal-aggregate-{index}", moment, price=114_200_000
                )
            )
        for index, moment in enumerate(
            (
                INCIDENT_START + timedelta(minutes=10),
                INCIDENT_START + timedelta(minutes=12),
            )
        ):
            self.seed(
                _private_observation(
                    f"heal-physical-{index}",
                    moment,
                    price=PHYSICAL_TOMAN,
                    trade_form="PHYSICAL",
                )
            )

    def test_genuine_quote_is_accepted_on_the_very_first_tick(self) -> None:
        moment = INCIDENT_START + timedelta(minutes=15)
        self.ingest(
            "heal-first",
            moment,
            _paper_sell(114_050_000),
            ingress_policy=SELF_HEAL_POLICY,
        )
        row = self.offer_row(moment)
        self.assertEqual(row["quality_state"], "ELIGIBLE")
        self.assertEqual(row["price_num"], 114_050_000.0)
        self.assertNotIn("price_sanity_action", self.attributes(moment))

    def test_copycat_quote_is_still_repaired_against_the_healed_anchor(self) -> None:
        moment = INCIDENT_START + timedelta(minutes=15)
        self.ingest(
            "heal-copycat",
            moment,
            _paper_buy(115_200_000),
            ingress_policy=SELF_HEAL_POLICY,
        )
        row = self.offer_row(moment)
        attributes = self.attributes(moment)
        self.assertEqual(row["quality_state"], "ELIGIBLE")
        self.assertEqual(row["price_num"], 114_200_000.0)
        self.assertEqual(attributes["price_sanity_action"], "CORRECTED_MILLION_OFFSET")
        self.assertEqual(attributes["price_offset_toman"], 1_000_000)


class GenuineMarketMoveTests(MarketStoreTestCase):
    """A real market-wide re-pricing must never be rewritten as a typo."""

    def test_physical_and_public_jump_keeps_the_paper_quote_untouched(self) -> None:
        base = INCIDENT_START
        for index in range(3):
            self.seed(
                _private_observation(
                    f"quiet-paper-{index}",
                    base + timedelta(seconds=index * 60),
                    price=PAPER_TOMAN,
                )
            )
        for index, moment in enumerate(
            (base + timedelta(seconds=10), base + timedelta(seconds=70))
        ):
            self.seed(
                _private_observation(
                    f"quiet-physical-{index}",
                    moment,
                    price=PHYSICAL_TOMAN,
                    trade_form="PHYSICAL",
                )
            )
        for index, moment in enumerate(
            (base + timedelta(seconds=20), base + timedelta(seconds=80))
        ):
            self.seed(
                _public_observation(
                    f"quiet-aggregate-{index}", moment, price=AGGREGATE_TOMAN
                )
            )
        jump_moment = base + timedelta(minutes=8)
        for index, offset in enumerate((-60, -30)):
            self.seed(
                _private_observation(
                    f"jump-physical-{index}",
                    jump_moment + timedelta(seconds=offset),
                    price=114_450_000,
                    trade_form="PHYSICAL",
                )
            )
        for index, offset in enumerate((-90, -60)):
            self.seed(
                _public_observation(
                    f"jump-aggregate-{index}",
                    jump_moment + timedelta(seconds=offset),
                    price=115_300_000,
                )
            )
        self.ingest("jump-paper", jump_moment, _paper_sell(115_300_000))
        row = self.offer_row(jump_moment)
        self.assertEqual(row["quality_state"], "ELIGIBLE")
        self.assertEqual(row["price_num"], 115_300_000.0)
        self.assertNotIn("price_sanity_action", self.attributes(jump_moment))

    def test_small_ounce_drift_does_not_excuse_a_million_typo(self) -> None:
        base = INCIDENT_START
        for index in range(4):
            moment = base + timedelta(minutes=index)
            self.seed(
                _private_observation(
                    f"oz-paper-{index}", moment, price=PAPER_TOMAN
                ),
                MarketObservation(
                    event_key=derive_event_key("oz-xau", str(index)),
                    source_code="XAUUSD",
                    source_family="EXTERNAL_MARKET",
                    event_time_utc=_iso(moment),
                    available_at_utc=_iso(moment + timedelta(seconds=1)),
                    instrument="XAUUSD",
                    market_label="EXTERNAL_REFERENCE",
                    settlement_term="SPOT",
                    trade_form="NOT_APPLICABLE",
                    event_type="QUOTE",
                    side="MID",
                    price="3760.00",
                    price_unit="USD_PER_TROY_OUNCE",
                    currency="USD",
                    parse_confidence=0.99,
                    parser_version="test",
                    quality_state="ELIGIBLE",
                    quality_policy_version="test",
                    is_conditional=False,
                    attributes={},
                ),
                MarketObservation(
                    event_key=derive_event_key("oz-herat", str(index)),
                    source_code="USD_HERAT",
                    source_family="TELEGRAM_PUBLIC",
                    event_time_utc=_iso(moment),
                    available_at_utc=_iso(moment + timedelta(seconds=1)),
                    instrument="USD_HERAT",
                    market_label="EXTERNAL_REFERENCE",
                    settlement_term="TOMORROW",
                    trade_form="PAPER_NORMAL",
                    event_type="QUOTE",
                    side="MID",
                    price=294_500,
                    price_unit="TOMAN_PER_USD",
                    currency="TOMAN",
                    parse_confidence=0.99,
                    parser_version="test",
                    quality_state="ELIGIBLE",
                    quality_policy_version="test",
                    is_conditional=False,
                    attributes={},
                ),
            )
        # Ounce ticks up by just +$3 (~+92k Toman per Mesghal, NOT +550k!).
        for index, offset in enumerate((8, 9)):
            moment = base + timedelta(minutes=offset)
            self.seed(
                MarketObservation(
                    event_key=derive_event_key("oz-xau-recent", str(index)),
                    source_code="XAUUSD",
                    source_family="EXTERNAL_MARKET",
                    event_time_utc=_iso(moment),
                    available_at_utc=_iso(moment + timedelta(seconds=1)),
                    instrument="XAUUSD",
                    market_label="EXTERNAL_REFERENCE",
                    settlement_term="SPOT",
                    trade_form="NOT_APPLICABLE",
                    event_type="QUOTE",
                    side="MID",
                    price="3763.00",
                    price_unit="USD_PER_TROY_OUNCE",
                    currency="USD",
                    parse_confidence=0.99,
                    parser_version="test",
                    quality_state="ELIGIBLE",
                    quality_policy_version="test",
                    is_conditional=False,
                    attributes={},
                ),
                MarketObservation(
                    event_key=derive_event_key("oz-herat-recent", str(index)),
                    source_code="USD_HERAT",
                    source_family="TELEGRAM_PUBLIC",
                    event_time_utc=_iso(moment),
                    available_at_utc=_iso(moment + timedelta(seconds=1)),
                    instrument="USD_HERAT",
                    market_label="EXTERNAL_REFERENCE",
                    settlement_term="TOMORROW",
                    trade_form="PAPER_NORMAL",
                    event_type="QUOTE",
                    side="MID",
                    price=294_500,
                    price_unit="TOMAN_PER_USD",
                    currency="TOMAN",
                    parse_confidence=0.99,
                    parser_version="test",
                    quality_state="ELIGIBLE",
                    quality_policy_version="test",
                    is_conditional=False,
                    attributes={},
                ),
            )
        typo_moment = base + timedelta(minutes=10)
        self.ingest("oz-typo", typo_moment, _paper_sell(115_300_000))
        row = self.offer_row(typo_moment)
        self.assertEqual(row["quality_state"], "ELIGIBLE")
        self.assertEqual(row["price_num"], float(PAPER_TOMAN))
        self.assertEqual(
            self.attributes(typo_moment).get("price_sanity_action"),
            "CORRECTED_MILLION_OFFSET",
        )

    def test_quarantined_starvation_recovers_via_raw_consensus(self) -> None:
        base = INCIDENT_START
        for index in range(4):
            self.seed(
                _private_observation(
                    f"stale-{index}", base + timedelta(seconds=index * 20), price=115_300_000
                )
            )
        # Isolated store (no external feeds) shifts to 113,950,000 (-1.35M away).
        # After 8 consistent raw quotes over >=180s, raw consensus heals the book.
        shift_start = base + timedelta(minutes=5)
        for index in range(8):
            self.ingest(
                f"shift-{index}",
                shift_start + timedelta(seconds=index * 30),
                _paper_sell(113_950_000),
            )
        healed_moment = shift_start + timedelta(seconds=8 * 30)
        self.ingest("shift-healed", healed_moment, _paper_sell(113_950_000))
        row = self.offer_row(healed_moment)
        self.assertEqual(row["quality_state"], "ELIGIBLE")
        self.assertEqual(row["price_num"], 113_950_000.0)
        self.assertNotIn("price_sanity_action", self.attributes(healed_moment))


def _minute_ticks(
    start: datetime,
    count: int,
    *,
    price: int,
    series_code: str = engine.ABSHODEH_PAPER_TOMORROW,
) -> list[tuple[str, int, float, bool, str]]:
    """Two deterministic ticks per minute for ``count`` minutes."""

    ticks: list[tuple[str, int, float, bool, str]] = []
    for index in range(count):
        minute = start + timedelta(minutes=index)
        for second in (5, 35):
            moment = minute + timedelta(seconds=second)
            ticks.append((series_code, int(moment.timestamp()), float(price), False, "SELL"))
    return ticks


class ChartDespikerTests(MarketStoreTestCase):
    """The chart store must never draw the ``115.3M`` spike."""

    def test_writer_repairs_the_million_offset_tick(self) -> None:
        writer = engine.ChartStoreWriter(self.root / "charts.sqlite3")
        self.addCleanup(writer.close)
        start = REOPEN_MOMENT.replace(second=0, microsecond=0)
        ticks = _minute_ticks(start, 5, price=PAPER_TOMAN)
        spike = start + timedelta(minutes=5)
        ticks.append(
            (
                engine.ABSHODEH_PAPER_TOMORROW,
                int(spike.timestamp()),
                115_300_000.0,
                False,
                "SELL",
            )
        )
        ticks.extend(_minute_ticks(spike + timedelta(minutes=1), 3, price=114_100_000))
        report = writer.write_ticks(ticks)
        self.assertEqual(report["ticks_rejected"], 0)
        self.assertGreaterEqual(report["repaired_million_offsets"], 1)
        rows = writer.connection.execute(
            """
            SELECT high, low, close FROM minute_bars
            WHERE series_code = ?
            """,
            (engine.ABSHODEH_PAPER_TOMORROW,),
        ).fetchall()
        self.assertTrue(rows)
        for high, low, _close in rows:
            self.assertLessEqual(high, PAPER_HIGH_TOMAN)
            self.assertGreaterEqual(low, 114_100_000.0)

    def test_unrepairable_abshodeh_spike_is_rejected(self) -> None:
        despiker = engine.CausalTickDespiker()
        base = int(REOPEN_MOMENT.timestamp())
        for offset in range(5):
            self.assertTrue(
                despiker.accept(
                    engine.ABSHODEH_PAPER_TOMORROW, base + offset, PAPER_TOMAN
                )
            )
        self.assertIsNone(
            despiker.normalize(
                engine.ABSHODEH_PAPER_TOMORROW, base + 60, 116_000_000.0
            )
        )

    def test_physical_sibling_jump_preserves_the_paper_tick(self) -> None:
        despiker = engine.CausalTickDespiker()
        base = int(REOPEN_MOMENT.timestamp())
        for offset in range(5):
            despiker.seed(engine.ABSHODEH_PAPER_TOMORROW, base + offset, PAPER_TOMAN)
        despiker.seed(
            engine.ABSHODEH_PHYSICAL_TOMORROW, base + 50, PHYSICAL_TOMAN
        )
        despiker.seed(
            engine.ABSHODEH_PHYSICAL_TOMORROW, base + 55, PHYSICAL_TOMAN + 950_000
        )
        self.assertEqual(
            despiker.normalize(
                engine.ABSHODEH_PAPER_TOMORROW, base + 60, 115_300_000.0
            ),
            115_300_000.0,
        )

    def test_overnight_gap_open_is_still_accepted_on_abshodeh(self) -> None:
        despiker = engine.CausalTickDespiker()
        base = int(REOPEN_MOMENT.timestamp())
        for _ in range(5):
            despiker.seed(engine.ABSHODEH_PAPER_TOMORROW, base, PAPER_TOMAN)
        gap_open = base + engine.DESPIKE_WINDOW_SECONDS + 1
        self.assertEqual(
            despiker.normalize(engine.ABSHODEH_PAPER_TOMORROW, gap_open, 118_000_000.0),
            118_000_000.0,
        )
        self.assertEqual(
            despiker.window(engine.ABSHODEH_PAPER_TOMORROW),
            ((gap_open, 118_000_000.0),),
        )

    def test_market_store_tail_reader_repairs_million_offsets(self) -> None:
        start = REOPEN_MOMENT.replace(second=0, microsecond=0)
        observations: list[MarketObservation] = []
        for index in range(6):
            for second in (5, 35):
                moment = start + timedelta(minutes=index, seconds=second)
                observations.append(
                    _private_observation(
                        f"tail-{index}-{second}", moment, price=PAPER_TOMAN
                    )
                )
                observations.append(
                    _private_observation(
                        f"tail-physical-{index}-{second}",
                        moment,
                        price=PHYSICAL_TOMAN,
                        trade_form="PHYSICAL",
                    )
                )
        observations.append(
            _private_observation(
                "tail-spike",
                start + timedelta(minutes=6, seconds=5),
                price=115_300_000,
            )
        )
        self.seed(*observations)
        ticks, diagnostics = engine.read_market_store_ticks(
            connection=self.connection,
            since_epoch=int(start.timestamp()) - 1,
        )
        self.assertTrue(diagnostics["available"])
        self.assertEqual(diagnostics["repaired_million_offsets"], 1)
        self.assertEqual(diagnostics["rejected_spikes"], 0)
        prices = [price for _code, _epoch, price, _trade, _side in ticks]
        self.assertTrue(prices)
        self.assertNotIn(115_300_000.0, prices)
        self.assertLessEqual(max(prices), float(PAPER_TOMAN))


def _quote(epoch: float, series: str, price: float) -> ExternalQuoteTick:
    return ExternalQuoteTick(
        occurred_epoch=float(epoch),
        available_epoch=float(epoch) + 1.0,
        series=series,
        price=float(price),
    )


def _scrubbed(
    epoch: float,
    price: int,
    *,
    trade_form: str = "PAPER_NORMAL",
    settlement: str = "TOMORROW",
    side: str = "SELL",
) -> ScrubbedOfferTick:
    return ScrubbedOfferTick(
        occurred_epoch=float(epoch),
        available_epoch=float(epoch) + 1.0,
        trade_form=trade_form,
        settlement=settlement,
        side=side,
        clean_price_toman=int(price),
        quantity=5.0,
        scrub_status="CLEAN",
        is_ml_spot_eligible=True,
    )


class LiveIntelligenceDespikerTests(unittest.TestCase):
    """The pre-bar guard repairs the burst before the causal 5m bars."""

    # The mesghal level of this incident is ~114.3M; the synthetic Herat dollar
    # is scaled so the implied parity sits on that level and the causal builder
    # emits bars (it rejects an implausible >15% basis by design).
    PARITY_FX_TOMAN = 270_000.0

    def _offers(self, *, unrepairable: bool = False) -> list[ScrubbedOfferTick]:
        epoch = int(REOPEN_MOMENT.replace(second=0, microsecond=0).timestamp())
        offers: list[ScrubbedOfferTick] = []
        for index in range(20):
            moment = epoch + index * 30
            offers.append(_scrubbed(moment, PAPER_TOMAN))
            offers.append(
                _scrubbed(moment + 1, PHYSICAL_TOMAN, trade_form="PHYSICAL", side="BUY")
            )
        spike = epoch + 20 * 30
        offers.append(_scrubbed(spike, 116_000_000 if unrepairable else 115_300_000))
        offers.append(_scrubbed(spike + 60, 114_100_000))
        return offers

    def _quotes(self, epoch: float, count: int = 45) -> list[ExternalQuoteTick]:
        quotes: list[ExternalQuoteTick] = []
        for index in range(count):
            moment = epoch + index * 15
            quotes.append(_quote(moment, "XAUUSD", 4_050.0))
            quotes.append(_quote(moment + 1, "HERAT_TOMORROW", self.PARITY_FX_TOMAN))
            quotes.append(_quote(moment + 2, "USDT_TOMAN", self.PARITY_FX_TOMAN - 500.0))
        return quotes

    def test_single_submarket_burst_is_repaired_before_the_bars(self) -> None:
        offers = self._offers()
        despiked = LivePrivateGoldIntelligenceEngine._despike_million_offset_offers(
            offers
        )
        repaired = [
            tick
            for tick in despiked
            if tick.trade_form == "PAPER_NORMAL"
            and tick.scrub_status == "CORRECTED_MILLION_OFFSET"
        ]
        self.assertEqual(len(repaired), 1)
        self.assertEqual(repaired[0].clean_price_toman, PAPER_TOMAN)
        dataset = build_causal_bar_dataset(despiked, self._quotes(offers[0].occurred_epoch))
        self.assertGreater(len(dataset), 0)
        for price in dataset.bar_price_toman:
            self.assertGreaterEqual(price, 114_100_000.0)
            self.assertLessEqual(price, PAPER_HIGH_TOMAN)

    def test_unrepairable_spike_is_quarantined(self) -> None:
        despiked = LivePrivateGoldIntelligenceEngine._despike_million_offset_offers(
            self._offers(unrepairable=True)
        )
        quarantined = [
            tick
            for tick in despiked
            if tick.scrub_status == "QUARANTINED_OUTLIER"
        ]
        self.assertEqual(len(quarantined), 1)
        self.assertIsNone(quarantined[0].clean_price_toman)
        self.assertFalse(quarantined[0].is_ml_spot_eligible)
        dataset = build_causal_bar_dataset(despiked, self._quotes(0.0))
        for price in dataset.bar_price_toman:
            self.assertLessEqual(price, PAPER_HIGH_TOMAN)
