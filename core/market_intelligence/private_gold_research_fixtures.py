"""Deterministic controlled replay data for behavioural tests and demos.

These fixtures exist so the research drivers are *runnable* without production
feeds.  They are synthetic: a good score on them says the code path works, never
that the model is accurate on the real market.
"""

from __future__ import annotations

import math
import random
from typing import Sequence

from core.market_intelligence.private_gold_factor_features import (
    OUNCE_TO_MESGHAL_705,
    ExternalQuoteTick,
    ScrubbedOfferTick,
)
from core.market_intelligence.private_gold_research_core import (
    RESEARCH_BAR_SECONDS,
    close_bar_cutoff,
)
from core.market_intelligence.private_gold_research_inputs import (
    MarketReplay,
    NewsRelease,
)

FIXTURE_VERSION = "private-gold-research-fixture-v1"
BASE_PRICE_TOMAN = 115_000_000.0
HERAT_TOMAN = 350_000.0
NEWS_CADENCE_BARS = 12
NEWS_DRIFT_BARS = 24


def synthetic_replay(
    *,
    bars: int = 576,
    seed: int = 20_260_805,
    news_beta_bps: float = 45.0,
    market_beta_bps: float = 6.0,
    start_epoch: int | None = None,
) -> tuple[MarketReplay, list[NewsRelease]]:
    """Build one deterministic market replay plus its point-in-time news feed."""

    if bars < 24:
        raise ValueError("at least 24 bars are needed for a controlled replay")
    step = int(RESEARCH_BAR_SECONDS)
    anchor = (
        int(start_epoch)
        if start_epoch is not None
        else int(1_780_000_000) - int(1_780_000_000) % step
    )
    rng = random.Random(int(seed))
    news_bars = list(range(NEWS_CADENCE_BARS, bars, NEWS_CADENCE_BARS))
    surprises = {index: rng.gauss(0.0, 1.0) for index in news_bars}
    flows = [rng.uniform(-1.0, 1.0) for _ in range(bars)]
    returns = [0.0] * bars
    for index in range(1, bars):
        news_component = 0.0
        for news_bar, surprise in surprises.items():
            age = index - news_bar
            if 1 <= age <= NEWS_DRIFT_BARS:
                news_component += (
                    float(news_beta_bps) * float(surprise) / float(NEWS_DRIFT_BARS)
                )
        market_component = float(market_beta_bps) * flows[index - 1]
        noise = rng.gauss(0.0, 3.0)
        returns[index] = max(
            -60.0, min(60.0, news_component + market_component + noise)
        )
    prices = [BASE_PRICE_TOMAN]
    for index in range(1, bars):
        prices.append(prices[-1] * math.exp(returns[index] / 10_000.0))
    herat = HERAT_TOMAN
    quotes: list[ExternalQuoteTick] = []
    for index in range(bars):
        bar_end = anchor + (index + 1) * step
        price = prices[index]
        herat *= 1.0 + rng.gauss(0.0, 0.0004)
        parity_target = price * math.exp(-rng.gauss(0.0, 3.0) / 10_000.0)
        xau = parity_target * OUNCE_TO_MESGHAL_705 / herat
        for series, value in (
            ("XAUUSD", xau),
            ("HERAT_TOMORROW", herat),
            ("HERAT_TODAY", herat * 0.9985),
            ("USDT_TOMAN", herat * 1.0015),
            ("PAXG", xau * 0.9995),
            ("GOLD_UNION", price * 0.997),
            ("COIN_IMAM_TOMAN", price * 1.09),
        ):
            quotes.append(
                ExternalQuoteTick(float(bar_end), float(bar_end), series, value)
            )
    return _assemble_fixture(anchor, step, bars, prices, flows, surprises, quotes)


def _assemble_fixture(
    anchor: int,
    step: int,
    bars: int,
    prices: list[float],
    flows: list[float],
    surprises: dict[int, float],
    quotes: list[ExternalQuoteTick],
) -> tuple[MarketReplay, list[NewsRelease]]:
    offers: list[ScrubbedOfferTick] = []
    releases: list[NewsRelease] = []
    for index in range(bars):
        bar_start = anchor + index * step
        bar_end = bar_start + step
        price = prices[index]
        flow = flows[index]
        buy_quantity = round(10.0 * (0.15 + 0.7 * (flow + 1.0) / 2.0), 6)
        sell_quantity = round(10.0 - buy_quantity, 6)
        occurred = bar_start + 30
        offers.append(
            ScrubbedOfferTick(
                occurred_epoch=float(occurred),
                available_epoch=float(occurred + 20),
                trade_form="PAPER_NORMAL",
                settlement="TOMORROW",
                side="BUY",
                clean_price_toman=int(round(price * 1.0002)),
                quantity=buy_quantity,
                scrub_status="CLEAN",
                is_ml_spot_eligible=True,
            )
        )
        offers.append(
            ScrubbedOfferTick(
                occurred_epoch=float(occurred + 120),
                available_epoch=float(occurred + 140),
                trade_form="PAPER_NORMAL",
                settlement="TOMORROW",
                side="SELL",
                clean_price_toman=int(round(price * 0.9998)),
                quantity=sell_quantity,
                scrub_status="CLEAN",
                is_ml_spot_eligible=True,
            )
        )
        if index % 5 == 2:
            offers.append(
                ScrubbedOfferTick(
                    occurred_epoch=float(occurred + 60),
                    available_epoch=float(occurred + 80),
                    trade_form="PHYSICAL",
                    settlement="TODAY",
                    side="BUY",
                    clean_price_toman=int(round(price * 0.998)),
                    quantity=3.0,
                    scrub_status="CLEAN",
                    is_ml_spot_eligible=False,
                )
            )
        if index % 7 == 3:
            offers.append(
                ScrubbedOfferTick(
                    occurred_epoch=float(occurred + 150),
                    available_epoch=float(occurred + 170),
                    trade_form="PAPER_REVERSE",
                    settlement="TOMORROW",
                    side="SELL",
                    clean_price_toman=int(round(price * 1.002)),
                    quantity=12.0,
                    scrub_status="CLEAN",
                    is_ml_spot_eligible=False,
                )
            )
        if index in surprises:
            surprise = surprises[index]
            releases.append(
                NewsRelease(
                    release_id=f"R{index:05d}",
                    event_code="CPI_YOY",
                    topic="INFLATION",
                    scheduled_epoch=float(bar_end),
                    published_epoch=float(bar_end),
                    available_epoch=float(bar_end + 30),
                    revision=1,
                    consensus=0.0,
                    actual=float(surprise),
                    surprise_z=float(surprise),
                    sign=1 if surprise > 0 else (-1 if surprise < 0 else 0),
                    confidence=0.7,
                    unit="Z",
                )
            )
    cutoff = close_bar_cutoff(anchor + bars * step, step)
    replay = MarketReplay(
        offers=tuple(offers),
        external_quotes=tuple(quotes),
        bar_seconds=step,
        cutoff_epoch=cutoff,
        provenance={
            "contract_version": "synthetic-controlled-replay",
            "fixture_version": FIXTURE_VERSION,
            "synthetic": True,
            "market_offers": {"file": "synthetic_offers", "records": len(offers)},
            "external_quotes": {"file": "synthetic_quotes", "records": len(quotes)},
            "causal_cleaning": {"gram_note_policy": "DISABLED"},
            "gram_note_policy": "DISABLED",
        },
    )
    return replay, releases


def synthetic_news_without_signal(
    releases: Sequence[NewsRelease],
) -> list[NewsRelease]:
    """Return the same schedule with no actionable surprise at all."""

    return [
        NewsRelease(
            release_id=record.release_id,
            event_code=record.event_code,
            topic=record.topic,
            scheduled_epoch=record.scheduled_epoch,
            published_epoch=record.published_epoch,
            available_epoch=record.available_epoch,
            revision=record.revision,
            consensus=0.0,
            actual=None,
            surprise_z=None,
            sign=0,
            confidence=0.0,
            unit=record.unit,
        )
        for record in releases
    ]
