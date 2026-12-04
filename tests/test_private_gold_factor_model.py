"""Hermetic causality, calendar, embargo and factor-recovery tests.

Every test executes: there is no ``skip``, no network, and no database.  The
suite proves the four properties that make the research engine trustworthy:

1. the pure-Python Jalali calendar matches ``jdatetime`` exactly;
2. no feature at ``t`` can move when future data, or a late backfill that
   occurred in the past but arrived later, is appended;
3. the PAXG and USDT bridges keep parity continuous while ``XAUUSD`` and Herat
   are closed;
4. planted structural factors are recovered, with the correct sign, by Model A
   and exact TreeSHAP.
"""

from __future__ import annotations

from collections import deque
import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest import mock

from core.market_intelligence.private_gold_factor_features import (
    CAUSAL_AUTOREGRESSIVE_STATE_FEATURES,
    EMAMI_COIN_OUNCES,
    FAMILY_FEATURE_NAMES,
    FEATURE_FAMILIES,
    FEATURE_FAMILY_MAP,
    FULL_FEATURE_NAMES,
    MESGHAL_705_FINE_GRAMS,
    OUNCE_TO_MESGHAL_705,
    STRUCTURAL_FEATURE_NAMES,
    TROY_OUNCE_GRAMS,
    ExternalQuoteTick,
    ScrubbedOfferTick,
    bar_end_epoch,
    build_causal_bar_dataset,
    effective_known_epoch,
    gregorian_to_jalali,
    iran_weekday_index,
    jalali_day_of_year,
    jalali_month_length,
    jalali_to_gregorian,
    parity_price_toman,
    tehran_datetime,
)
from core.market_intelligence.private_gold_factor_model import (
    DEFAULT_EMBARGO_SECONDS,
    PurgedSplit,
    design_matrix,
    explain_structural_factors,
    purged_chronological_split,
    regression_metrics,
    train_and_explain_factor_models,
    tree_shap_matrix,
    walk_forward_cv_stability,
    write_research_artifacts,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
BAR_STEP = 300
DAY = 86_400


def load_cli_module():
    """Import ``scripts/train_private_gold_factor_model.py`` by path."""

    path = REPO_ROOT / "scripts" / "train_private_gold_factor_model.py"
    spec = importlib.util.spec_from_file_location(
        "train_private_gold_factor_model", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def aligned_epoch(base: int) -> int:
    return int(base) - (int(base) % BAR_STEP)


def planted_start_epoch() -> int:
    """A Jalali month start, so a ~42-day planted window spans a month end."""

    base = aligned_epoch(1_780_000_000)
    for offset in range(0, 800):
        candidate = base + offset * DAY
        teh = tehran_datetime(candidate)
        jy, jm, jd = gregorian_to_jalali(teh.year, teh.month, teh.day)
        if jd == 1 and jm <= 6:
            return aligned_epoch(candidate)
    raise AssertionError("no Jalali month-start anchor found")


def _offer(
    occurred: int,
    *,
    trade_form: str = "PAPER_NORMAL",
    settlement: str = "TOMORROW",
    side: str = "BUY",
    price: int,
    quantity: float = 5.0,
    available_offset: int = 30,
    eligible: bool = True,
    status: str = "CLEAN",
    deferred_day_tag: str | None = None,
) -> ScrubbedOfferTick:
    return ScrubbedOfferTick(
        occurred_epoch=float(occurred),
        available_epoch=float(occurred + available_offset),
        trade_form=trade_form,
        settlement=settlement,
        side=side,
        clean_price_toman=int(price),
        quantity=float(quantity),
        scrub_status=status,
        is_ml_spot_eligible=eligible,
        deferred_day_tag=deferred_day_tag,
    )


def market_streams(
    *,
    bars: int,
    start_epoch: int,
    seed: int = 20_260_804,
    xau_start: float = 3_400.0,
    herat_start: float = 118_000.0,
    usdt_premium: float = 0.0015,
    planted: bool = False,
    planted_noise_bps: float = 6.0,
    session: tuple[float, float] | None = None,
) -> tuple[list[ScrubbedOfferTick], list[ExternalQuoteTick]]:
    """Deterministic 5-minute offer and macro streams (no randomness leaks).

    ``session`` restricts production to Tehran hours ``[low, high)``, which is
    how a 1,500-bar planted fixture is stretched over ~6 weeks so that every
    calendar effect appears inside both the training and the evaluation
    window.
    """

    rng = random.Random(seed)
    offers: list[ScrubbedOfferTick] = []
    ticks: list[ExternalQuoteTick] = []
    xau = xau_start
    herat = herat_start
    bucket_flow: deque[tuple[float, float]] = deque(maxlen=4)
    produced = 0
    slot = 0
    session_active = False
    while produced < bars:
        t = start_epoch + slot * BAR_STEP
        slot += 1
        if session is not None:
            teh = tehran_datetime(t)
            hour = teh.hour + teh.minute / 60.0
            active = session[0] <= hour < session[1]
            if not active:
                continue
            if active and not session_active:
                bucket_flow.clear()
            session_active = active
        index = produced
        xau *= 1.0 + rng.gauss(0.0, 0.0004)
        herat *= 1.0 + rng.gauss(0.0, 0.0006)
        # The Tether/Herat premium breathes like the real retail market, so
        # ``usdt_herat_spread_bps`` is a live feature and not a constant.
        premium = usdt_premium + 0.0040 * math.sin(index / 50.0)
        usdt = herat * (1.0 + premium)
        ticks.append(ExternalQuoteTick(float(t), float(t), "XAUUSD", xau))
        ticks.append(ExternalQuoteTick(float(t), float(t), "HERAT_TOMORROW", herat))
        ticks.append(ExternalQuoteTick(float(t), float(t), "HERAT_TODAY", herat * 0.9985))
        ticks.append(ExternalQuoteTick(float(t), float(t), "USDT_TOMAN", usdt))
        ticks.append(ExternalQuoteTick(float(t), float(t), "PAXG", xau * 0.9995))
        ticks.append(ExternalQuoteTick(float(t), float(t), "GOLD_UNION", 117_400_000.0))
        ticks.append(
            ExternalQuoteTick(float(t), float(t), "COIN_IMAM_TOMAN", 127_000_000.0)
        )
        parity = parity_price_toman(xau, herat)
        buy_share = 0.15 + 0.7 * rng.random()
        buy_qty = round(10.0 * buy_share, 6)
        sell_qty = round(10.0 * (1.0 - buy_share), 6)
        if planted:
            teh = tehran_datetime(t)
            jalali_year, jalali_month, jalali_dom = gregorian_to_jalali(
                teh.year, teh.month, teh.day
            )
            month_length = jalali_month_length(jalali_year, jalali_month)
            is_thursday = 1.0 if iran_weekday_index(teh) == 5 else 0.0
            is_month_end = 1.0 if jalali_dom >= month_length - 4 else 0.0
            spread_bps = 10_000.0 * math.log(usdt / herat)
            ofi_window = list(bucket_flow)
            total_window = sum(item[0] + item[1] for item in ofi_window)
            ofi_qty = (
                sum(item[0] - item[1] for item in ofi_window) / total_window
                if total_window > 0.0
                else 0.0
            )
            basis_bps = (
                35.0 * is_thursday
                + 30.0 * is_month_end
                + 0.4 * spread_bps
                + 25.0 * ofi_qty
                + rng.gauss(0.0, planted_noise_bps)
            )
        else:
            basis_bps = rng.gauss(0.0, 4.0)
        bucket_flow.append((buy_qty, sell_qty))
        price = parity * math.exp(basis_bps / 10_000.0)
        occurred = t - 240
        offers.append(_offer(occurred, side="BUY", price=price, quantity=buy_qty))
        offers.append(
            _offer(occurred + 120, side="SELL", price=price, quantity=sell_qty)
        )
        offers.append(
            _offer(
                occurred + 60,
                trade_form="PAPER_REVERSE",
                settlement="TODAY",
                side="SELL",
                price=price * 1.0015,
                quantity=14.0,
                eligible=False,
                status="TAGGED_DEFERRED_SETTLEMENT",
                deferred_day_tag="SATURDAY",
            )
        )
        offers.append(
            _offer(
                occurred + 150,
                trade_form="PHYSICAL",
                settlement="TODAY",
                side="BUY",
                price=price * 0.9985,
                quantity=3.0,
                eligible=False,
            )
        )
        if index % 7 == 3:
            offers.append(
                _offer(
                    occurred + 200,
                    trade_form="PAPER_SWIM",
                    side="BUY",
                    price=price * 1.0008,
                    quantity=1.5,
                    eligible=False,
                    status="TAGGED_CONDITIONAL_OFFER",
                )
            )
        produced += 1
    return offers, ticks


class JalaliCalendarTests(unittest.TestCase):
    """Exact Gregorian <-> Jalali arithmetic and the Iranian week."""

    def test_reference_dates_match_the_plan(self) -> None:
        self.assertEqual(gregorian_to_jalali(2026, 8, 20), (1405, 5, 29))
        self.assertEqual(gregorian_to_jalali(2026, 12, 3), (1405, 9, 12))
        self.assertEqual(gregorian_to_jalali(2024, 3, 20), (1403, 1, 1))
        self.assertEqual(gregorian_to_jalali(2025, 3, 21), (1404, 1, 1))
        self.assertEqual(gregorian_to_jalali(2026, 3, 21), (1405, 1, 1))
        self.assertEqual(gregorian_to_jalali(2027, 3, 21), (1406, 1, 1))
        self.assertEqual(jalali_to_gregorian(1405, 5, 29), (2026, 8, 20))
        self.assertEqual(jalali_to_gregorian(1403, 1, 1), (2024, 3, 20))

    def test_matches_jdatetime_over_forty_years(self) -> None:
        import jdatetime

        start = datetime(1990, 1, 1, tzinfo=timezone.utc)
        checked = 0
        for offset in range(0, 40 * 366):
            day = start + timedelta(days=offset)
            reference = jdatetime.date.fromgregorian(date=day.date())
            self.assertEqual(
                gregorian_to_jalali(day.year, day.month, day.day),
                (reference.year, reference.month, reference.day),
                msg=f"gregorian_to_jalali disagreed on {day.date()}",
            )
            self.assertEqual(
                jalali_to_gregorian(reference.year, reference.month, reference.day),
                (day.year, day.month, day.day),
                msg=f"jalali_to_gregorian disagreed on {reference}",
            )
            checked += 1
        self.assertEqual(checked, 40 * 366)

    def test_leap_years_and_esfand_length(self) -> None:
        import jdatetime

        for year in range(1390, 1441):
            self.assertEqual(
                jalali_month_length(year, 12) == 30,
                jdatetime.date(year, 1, 1).isleap(),
                msg=f"Esfand length disagreed for {year}",
            )
        self.assertEqual(jalali_month_length(1403, 12), 30)
        self.assertEqual(jalali_month_length(1404, 12), 29)
        self.assertEqual(jalali_month_length(1408, 12), 30)
        self.assertEqual(jalali_month_length(1405, 1), 31)
        self.assertEqual(jalali_month_length(1405, 7), 30)
        self.assertEqual(jalali_to_gregorian(1403, 12, 30), (2025, 3, 20))
        with self.assertRaises(ValueError):
            jalali_to_gregorian(1404, 12, 30)

    def test_day_of_year_and_month_bounds(self) -> None:
        self.assertEqual(jalali_day_of_year(1405, 1, 1), 1)
        self.assertEqual(jalali_day_of_year(1405, 1, 31), 31)
        self.assertEqual(jalali_day_of_year(1405, 7, 1), 31 * 6 + 1)
        self.assertEqual(jalali_day_of_year(1405, 12, 29), 365)
        self.assertEqual(jalali_day_of_year(1403, 12, 30), 366)
        with self.assertRaises(ValueError):
            jalali_month_length(1405, 13)
        with self.assertRaises(ValueError):
            gregorian_to_jalali(2026, 13, 1)

    def test_iranian_weekday_index(self) -> None:
        saturday = datetime(2026, 8, 22, 12, 0, tzinfo=timezone.utc)
        thursday = datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc)
        friday = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(iran_weekday_index(saturday), 0)
        self.assertEqual(iran_weekday_index(thursday), 5)
        self.assertEqual(iran_weekday_index(friday), 6)
        epoch = saturday.timestamp()
        self.assertEqual(iran_weekday_index(tehran_datetime(epoch)), 0)
        for offset in range(7):
            moment = saturday + timedelta(days=offset)
            self.assertEqual(
                iran_weekday_index(moment), (moment.weekday() + 2) % 7
            )


class FeatureContractTests(unittest.TestCase):
    """Physical constants, feature families, and causal bar envelopes."""

    def test_physical_constants(self) -> None:
        self.assertAlmostEqual(TROY_OUNCE_GRAMS, 31.1034768, places=9)
        self.assertAlmostEqual(MESGHAL_705_FINE_GRAMS, 3.2488515, places=6)
        self.assertAlmostEqual(OUNCE_TO_MESGHAL_705, 9.573683755, places=6)
        self.assertAlmostEqual(EMAMI_COIN_OUNCES, 0.2353338, places=6)
        self.assertAlmostEqual(
            parity_price_toman(3_400.0, 120_000.0),
            3_400.0 * 120_000.0 / OUNCE_TO_MESGHAL_705,
            places=6,
        )
        self.assertEqual(parity_price_toman(0.0, 120_000.0), 0.0)

    def test_feature_family_partition(self) -> None:
        self.assertEqual(set(FEATURE_FAMILY_MAP), set(FULL_FEATURE_NAMES))
        self.assertEqual(len(set(FULL_FEATURE_NAMES)), len(FULL_FEATURE_NAMES))
        self.assertEqual(len(STRUCTURAL_FEATURE_NAMES), 69)
        self.assertEqual(len(CAUSAL_AUTOREGRESSIVE_STATE_FEATURES), 8)
        self.assertEqual(len(FULL_FEATURE_NAMES), 77)
        for family in FEATURE_FAMILIES:
            members = FAMILY_FEATURE_NAMES[family]
            self.assertTrue(members, msg=f"empty family {family}")
            for name in members:
                self.assertEqual(FEATURE_FAMILY_MAP[name], family)
        for name in CAUSAL_AUTOREGRESSIVE_STATE_FEATURES:
            self.assertNotIn(name, STRUCTURAL_FEATURE_NAMES)

    def test_bar_envelope_is_half_open(self) -> None:
        base = 1_780_000_200
        self.assertEqual(bar_end_epoch(base), base + 300)
        self.assertEqual(bar_end_epoch(base + 299), base + 300)
        self.assertEqual(bar_end_epoch(base + 300), base + 600)
        self.assertEqual(effective_known_epoch(10.0, 4.0), 10.0)
        self.assertEqual(effective_known_epoch(4.0, 10.0), 10.0)

class ZeroLookaheadTests(unittest.TestCase):
    """Bit-for-bit proof that no future or late arrival moves a past bar."""

    def setUp(self) -> None:
        self.start = aligned_epoch(1_780_000_000)
        self.offers, self.ticks = market_streams(
            bars=2 * 288, start_epoch=self.start, seed=4_242
        )
        self.cutoff = self.start + DAY

    def _rows_until(self, dataset, cutoff: int) -> tuple[list[int], dict]:
        epochs = list(dataset.bar_end_epoch)
        keep = [index for index, epoch in enumerate(epochs) if epoch <= cutoff]
        feature_rows = {
            name: tuple(dataset.feature(name)[index] for index in keep)
            for name in FULL_FEATURE_NAMES
        }
        targets = {
            "bar_price_toman": tuple(dataset.bar_price_toman[i] for i in keep),
            "parity_price_toman": tuple(dataset.parity_price_toman[i] for i in keep),
            "target_basis_bps": tuple(dataset.target_basis_bps[i] for i in keep),
            "target_basis_toman": tuple(dataset.target_basis_toman[i] for i in keep),
        }
        return [epochs[index] for index in keep], {
            "features": feature_rows,
            "targets": targets,
        }

    def test_future_shocks_and_delayed_backfill_are_causally_invisible(self) -> None:
        baseline = build_causal_bar_dataset(self.offers, self.ticks)
        truncated = build_causal_bar_dataset(
            [offer for offer in self.offers if offer.available_epoch <= self.cutoff],
            [tick for tick in self.ticks if tick.available_epoch <= self.cutoff],
        )

        future_offers: list[ScrubbedOfferTick] = []
        future_ticks: list[ExternalQuoteTick] = []
        for step in range(1, 49):
            t = self.cutoff + step * BAR_STEP
            # Placed inside the bucket but after the bucket's own real mark, so
            # the shock is not masked by the same-bucket baseline tick.
            future_ticks.append(ExternalQuoteTick(t - 100, t - 100, "XAUUSD", 90_000.0))
            future_ticks.append(
                ExternalQuoteTick(t - 90, t - 90, "HERAT_TOMORROW", 9_000_000.0)
            )
            future_offers.append(
                _offer(t - 120, price=1_500_000_000, quantity=999.0)
            )
            future_offers.append(
                _offer(t - 60, side="SELL", price=1_700_000_000, quantity=999.0)
            )
            # A second legally-known outlier moves the bucket median, so the
            # "corruption is real" check below cannot pass trivially.
            future_offers.append(
                _offer(t - 30, side="BUY", price=1_600_000_000, quantity=999.0)
            )
        # A late backfill: it occurred inside the compared window but only
        # became available ten days later, so it must not touch that window.
        for offset in range(1, 12):
            occurred = self.cutoff - offset * BAR_STEP - 120
            future_offers.append(
                _offer(
                    occurred,
                    price=7_777_777 if offset % 2 else 999_999_999,
                    quantity=500.0,
                    available_offset=10 * DAY,
                )
            )
        corrupted = build_causal_bar_dataset(
            list(self.offers) + future_offers, list(self.ticks) + future_ticks
        )

        base_epochs, base_payload = self._rows_until(baseline, self.cutoff)
        self.assertGreaterEqual(len(base_epochs), 280)
        for label, other in (("truncated", truncated), ("corrupted", corrupted)):
            other_epochs, other_payload = self._rows_until(other, self.cutoff)
            self.assertEqual(
                base_epochs,
                other_epochs,
                msg=f"{label} changed which bars exist before the cutoff",
            )
            for name in FULL_FEATURE_NAMES:
                self.assertEqual(
                    base_payload["features"][name],
                    other_payload["features"][name],
                    msg=f"{label} moved feature {name} before the cutoff",
                )
            for name, values in base_payload["targets"].items():
                self.assertEqual(
                    values,
                    other_payload["targets"][name],
                    msg=f"{label} moved target {name} before the cutoff",
                )

        # The corruption is real: after the cutoff the same bars change, which
        # proves the equality asserted above is not vacuous.
        later_baseline = [
            value
            for epoch, value in zip(baseline.bar_end_epoch, baseline.bar_price_toman)
            if epoch > self.cutoff
        ]
        later_corrupted = [
            value
            for epoch, value in zip(corrupted.bar_end_epoch, corrupted.bar_price_toman)
            if epoch > self.cutoff
        ]
        self.assertTrue(later_baseline)
        self.assertNotEqual(later_baseline, later_corrupted)

    def test_backfill_never_rewrites_a_historical_target_price(self) -> None:
        baseline = build_causal_bar_dataset(self.offers, self.ticks)
        backfill_only = build_causal_bar_dataset(
            list(self.offers)
            + [
                _offer(
                    epoch - 120,
                    price=2_000_000_000,
                    quantity=400.0,
                    available_offset=5 * DAY,
                )
                for epoch in baseline.bar_end_epoch
                if epoch <= self.cutoff
            ],
            list(self.ticks),
        )
        base_prices = [
            price
            for epoch, price in zip(baseline.bar_end_epoch, baseline.bar_price_toman)
            if epoch <= self.cutoff
        ]
        other_prices = [
            price
            for epoch, price in zip(backfill_only.bar_end_epoch, backfill_only.bar_price_toman)
            if epoch <= self.cutoff
        ]
        self.assertEqual(base_prices, other_prices)
        self.assertTrue(base_prices)

class ExternalBridgeTests(unittest.TestCase):
    """Weekend XAU->PAXG and off-hours Herat->USDT bridging stays continuous."""

    def setUp(self) -> None:
        self.start = aligned_epoch(1_780_000_000)
        self.xau0 = 3_400.0
        self.herat0 = 118_000.0

    def _offer_pair(self, t: int, parity: float) -> list[ScrubbedOfferTick]:
        return [
            _offer(t - 240, side="BUY", price=parity, quantity=4.0),
            _offer(t - 120, side="SELL", price=parity, quantity=4.0),
        ]

    def test_paxg_bridge_keeps_parity_continuous_through_a_36h_xau_closure(self) -> None:
        open_bars, closed_bars, resume_bars = 144, 432, 72
        total = open_bars + closed_bars + resume_bars
        drift = 0.015
        offers: list[ScrubbedOfferTick] = []
        ticks: list[ExternalQuoteTick] = []
        for index in range(total):
            t = self.start + index * BAR_STEP
            if index < open_bars:
                xau = self.xau0
                paxg = self.xau0 * 0.9995
            elif index < open_bars + closed_bars:
                progress = (index - open_bars + 1) / float(closed_bars)
                xau = None
                paxg = self.xau0 * (1.0 + drift * progress) * 0.9995
            else:
                xau = self.xau0 * (1.0 + drift)
                paxg = self.xau0 * (1.0 + drift) * 0.9995
            if xau is not None:
                ticks.append(ExternalQuoteTick(t, t, "XAUUSD", xau))
            ticks.append(ExternalQuoteTick(t, t, "PAXG", paxg))
            ticks.append(ExternalQuoteTick(t, t, "HERAT_TOMORROW", self.herat0))
            offers.extend(self._offer_pair(t, self.xau0 * self.herat0 / OUNCE_TO_MESGHAL_705))

        dataset = build_causal_bar_dataset(offers, ticks)
        self.assertEqual(len(dataset), total)
        xau_series = list(dataset.xau_eff_usd)
        before = xau_series[open_bars - 1]
        gap_end = xau_series[open_bars + closed_bars - 1]
        resumed = xau_series[open_bars + closed_bars]
        self.assertAlmostEqual(before, self.xau0, places=6)
        self.assertAlmostEqual(gap_end / before, 1.0 + drift, delta=0.001)
        self.assertAlmostEqual(resumed / gap_end, 1.0, delta=0.001)
        jumps = [abs(value) for value in dataset.feature("xau_ret_15m_bps") if value]
        self.assertTrue(jumps)
        self.assertLess(max(jumps), 60.0)
        self.assertGreater(gap_end, before * 1.010)

    def test_herat_bridge_keeps_fx_continuous_through_off_hours(self) -> None:
        open_bars, closed_bars = 144, 288
        total = open_bars + closed_bars + 48
        drift = 0.010
        premium = 0.0015
        xau = self.xau0
        offers: list[ScrubbedOfferTick] = []
        ticks: list[ExternalQuoteTick] = []
        for index in range(total):
            t = self.start + index * BAR_STEP
            ticks.append(ExternalQuoteTick(t, t, "XAUUSD", xau))
            if index < open_bars:
                herat = self.herat0
                usdt = herat * (1.0 + premium)
            elif index < open_bars + closed_bars:
                progress = (index - open_bars + 1) / float(closed_bars)
                herat = None
                usdt = self.herat0 * (1.0 + drift * progress) * (1.0 + premium)
            else:
                herat = self.herat0 * (1.0 + drift)
                usdt = herat * (1.0 + premium)
            if herat is not None:
                ticks.append(ExternalQuoteTick(t, t, "HERAT_TOMORROW", herat))
            ticks.append(ExternalQuoteTick(t, t, "USDT_TOMAN", usdt))
            offers.extend(self._offer_pair(t, xau * self.herat0 / OUNCE_TO_MESGHAL_705))

        dataset = build_causal_bar_dataset(offers, ticks)
        fx_series = list(dataset.fx_eff_toman)
        before = fx_series[open_bars - 1]
        gap_end = fx_series[open_bars + closed_bars - 1]
        resumed = fx_series[open_bars + closed_bars]
        self.assertAlmostEqual(before, self.herat0, places=6)
        # One USDT freshness envelope (1800s) of drift is the documented lag.
        self.assertAlmostEqual(gap_end / before, 1.0 + drift, delta=0.001)
        self.assertAlmostEqual(resumed / gap_end, 1.0, delta=0.001)
        jumps = [abs(value) for value in dataset.feature("parity_ret_15m_bps") if value]
        self.assertTrue(jumps)
        self.assertLess(max(jumps), 60.0)

    def test_stale_beyond_carry_envelope_yields_no_parity(self) -> None:
        offers: list[ScrubbedOfferTick] = []
        ticks = [ExternalQuoteTick(self.start, self.start, "XAUUSD", self.xau0)]
        ticks.append(
            ExternalQuoteTick(self.start, self.start, "HERAT_TOMORROW", self.herat0)
        )
        days = 5
        for index in range(0, days * 288):
            t = self.start + index * BAR_STEP
            offers.extend(
                self._offer_pair(t, self.xau0 * self.herat0 / OUNCE_TO_MESGHAL_705)
            )
        dataset = build_causal_bar_dataset(offers, ticks)
        self.assertTrue(len(dataset) > 800)
        last = dataset.bar_end_epoch[-1]
        self.assertLessEqual(last, self.start + 259_200 + BAR_STEP)
        self.assertTrue(all(parity > 0.0 for parity in dataset.parity_price_toman))
        self.assertLess(len(dataset), days * 288)


class PurgedSplitTests(unittest.TestCase):
    """Chronological 70/15/15 with a 24-hour purged embargo on both edges."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.start = aligned_epoch(1_780_000_000)
        cls.offers, cls.ticks = market_streams(
            bars=1_500, start_epoch=cls.start, seed=7_777
        )
        cls.dataset = build_causal_bar_dataset(cls.offers, cls.ticks)

    def test_embargo_and_forward_label_clearance(self) -> None:
        import numpy as np

        epochs = np.asarray(self.dataset.bar_end_epoch, dtype=np.int64)
        train, val, test = purged_chronological_split(epochs)
        self.assertGreaterEqual(epochs[val[0]] - epochs[train[-1]], DAY)
        self.assertGreaterEqual(epochs[test[0]] - epochs[val[-1]], DAY)
        self.assertLess(epochs[train[-1]] + 900, epochs[val[0]])
        self.assertLess(epochs[val[-1]] + 900, epochs[test[0]])
        self.assertLess(train[-1], val[0])
        self.assertLess(val[-1], test[0])
        self.assertEqual(int(train[0]), 0)
        self.assertEqual(int(test[-1]), int(epochs.size) - 1)
        purged = int(val[0] - train[-1] - 1) + int(test[0] - val[-1] - 1)
        self.assertEqual(train.size + val.size + test.size + purged, epochs.size)
        boundaries = PurgedSplit(
            train=train, val=val, test=test, embargo_seconds=DEFAULT_EMBARGO_SECONDS
        ).boundaries(epochs)
        self.assertEqual(boundaries["embargo_seconds"], DAY)
        self.assertGreaterEqual(boundaries["forward_label_clear_seconds"], DAY - 900)
        self.assertGreater(boundaries["train_rows"], boundaries["val_rows"])

    def test_unsorted_and_short_histories_are_rejected(self) -> None:
        import numpy as np

        with self.assertRaises(ValueError):
            purged_chronological_split(np.array([0, 300, 600, 900, 1200, 1500, 1800, 2100]))
        with self.assertRaises(ValueError):
            purged_chronological_split(np.array([0, 300, 600, 900, 1200, 1500, 1800, 400]))
        with self.assertRaises(ValueError):
            purged_chronological_split(np.arange(0, 3000, 300), train_frac=0.6, val_frac=0.4)

    def test_model_c_training_rows_respect_the_forward_guarantee(self) -> None:
        import numpy as np

        epochs = np.asarray(self.dataset.bar_end_epoch, dtype=np.int64)
        forward = np.asarray(
            self.dataset.target_fwd_basis_change_15m_bps, dtype=np.float64
        )
        train, val, _test = purged_chronological_split(epochs)
        safe = epochs + 900 <= epochs[train[-1]]
        expected = int(np.sum(safe[train] & np.isfinite(forward[train])))
        result = train_and_explain_factor_models(
            self.dataset,
            n_estimators=40,
            early_stopping_rounds=0,
            shap_max_samples=250,
            run_walk_forward=False,
            n_jobs=2,
        )
        report = result["report"]
        self.assertEqual(report["model_c_forecast_15m"]["train_rows"], expected)
        self.assertLess(int(epochs[train[-1]]) + 900, int(epochs[val[0]]))
        self.assertIsNotNone(report["model_c_forecast_15m"]["ic_spearman"])
        for key in ("model_a_structural_lgbm", "model_b_nowcast_lgbm"):
            self.assertIn(key, report["evaluation"]["models"])
            self.assertGreater(report["evaluation"]["models"][key]["test"]["rows"], 0)


class PlantedFactorRecoveryTests(unittest.TestCase):
    """Model A + exact TreeSHAP must recover the planted structure."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.start = planted_start_epoch()
        offers, ticks = market_streams(
            bars=1_500,
            start_epoch=cls.start,
            seed=20_260_804,
            planted=True,
            session=(12.0, 15.0),
        )
        cls.dataset = build_causal_bar_dataset(offers, ticks)
        cls.result = train_and_explain_factor_models(
            cls.dataset,
            n_estimators=1_200,
            early_stopping_rounds=60,
            shap_max_samples=1_500,
            n_jobs=4,
        )
        cls.report = cls.result["report"]
        cls.discovery = cls.report["shap_structural_discovery"]
        cls.models = cls.report["evaluation"]["models"]

    def test_model_a_beats_naive_baselines_out_of_sample(self) -> None:
        structural = self.models["model_a_structural_lgbm"]["test"]["mae_bps"]
        zero = self.models["baseline_zero_basis"]["test"]["mae_bps"]
        static = self.models["baseline_static_median_basis"]["test"]["mae_bps"]
        self.assertLess(structural, 0.65 * zero)
        self.assertLess(structural, 0.65 * static)
        self.assertGreater(
            self.models["model_a_structural_lgbm"]["test"]["mae_toman"], 0.0
        )

    def test_treeshap_recovers_the_planted_fx_and_flow_factors(self) -> None:
        ranked = self.discovery["top_individual_factors"]
        top = [row["feature"] for row in ranked[:12]]
        by_name = {row["feature"]: row for row in ranked}
        self.assertIn("usdt_herat_spread_bps", top)
        self.assertIn("ofi_qty_15m", top)
        self.assertGreater(
            by_name["usdt_herat_spread_bps"]["spearman_feature_vs_shap"], 0.2
        )
        self.assertGreater(by_name["ofi_qty_15m"]["spearman_feature_vs_shap"], 0.2)
        self.assertGreater(
            by_name["usdt_herat_spread_bps"]["q80_minus_q20_bps"], 0.0
        )
        self.assertGreater(by_name["ofi_qty_15m"]["q80_minus_q20_bps"], 0.0)

    def test_weekday_and_jalali_month_end_effects_appear_with_planted_sign(self) -> None:
        profiles = self.discovery["weekday_profile"]
        self.assertEqual(len(profiles), 7)
        thursday = profiles[5]
        others = [row["mean_actual_basis_bps"] for row in profiles if row["samples"]]
        self.assertGreater(thursday["samples"], 50)
        self.assertGreater(thursday["mean_weekday_shap_bps"], 0.0)
        overall = sum(others) / len(others)
        self.assertGreater(thursday["mean_actual_basis_bps"], overall + 10.0)

        month_profile = self.discovery["jalali_month_position_profile"]
        self.assertEqual(len(month_profile), 6)
        bucket = {row["bucket"]: row for row in month_profile}
        self.assertGreater(bucket["days 26-31"]["samples"], 30)
        self.assertGreater(bucket["days 26-31"]["mean_calendar_shap_bps"], 0.0)
        self.assertGreater(
            bucket["days 26-31"]["mean_actual_basis_bps"],
            bucket["days 11-15"]["mean_actual_basis_bps"] + 10.0,
        )

        ranked = {row["feature"]: row for row in self.discovery["top_individual_factors"]}
        weekday_aliases = ["is_thursday", "iran_weekday"]
        month_aliases = [
            "is_jalali_month_end_5d",
            "jalali_days_to_month_end",
            "jalali_day_of_month",
        ]
        top_twenty = [
            row["feature"] for row in self.discovery["top_individual_factors"][:20]
        ]
        self.assertTrue(
            any(name in top_twenty for name in weekday_aliases),
            msg=f"no weekday encoding in top 20: {top_twenty}",
        )
        self.assertTrue(
            any(name in top_twenty for name in month_aliases),
            msg=f"no month-end encoding in top 20: {top_twenty}",
        )
        best_weekday = max(
            abs(ranked[name]["spearman_feature_vs_shap"])
            for name in weekday_aliases
            if name in ranked
        )
        self.assertGreater(best_weekday, 0.1)

    def test_hourly_profile_and_family_shares(self) -> None:
        hours = self.discovery["hourly_tehran_profile"]
        self.assertEqual(len(hours), 24)
        self.assertEqual([row["tehran_hour"] for row in hours], list(range(24)))
        total_samples = sum(row["samples"] for row in hours)
        self.assertEqual(total_samples, self.discovery["samples"])
        shares = sum(row["share_pct"] for row in self.discovery["family_importance"])
        self.assertAlmostEqual(shares, 100.0, places=6)
        importances = [
            row["mean_abs_shap_bps"] for row in self.discovery["family_importance"]
        ]
        self.assertEqual(importances, sorted(importances, reverse=True))
        self.assertEqual(
            self.report["summary"]["top_family"],
            self.discovery["family_importance"][0]["family"],
        )
        families = {row["family"] for row in self.discovery["family_importance"]}
        self.assertEqual(families, set(FEATURE_FAMILIES[:-1]))
        self.assertGreater(self.discovery["samples"], 100)

    def test_walk_forward_stability_is_reported(self) -> None:
        stability = self.report["walk_forward_cv_stability"]
        self.assertGreaterEqual(len(stability["folds"]), 2)
        self.assertIsNotNone(stability["mean_rank_correlation"])
        for fold in stability["folds"]:
            self.assertIn("family_share_pct", fold)
            self.assertEqual(
                set(fold["family_share_pct"]), set(FEATURE_FAMILIES[:-1])
            )

    def test_shap_matrix_and_metrics_helpers(self) -> None:
        import numpy as np

        model = self.result["models"]["model_a_structural_lgbm"]
        features = design_matrix(self.dataset, STRUCTURAL_FEATURE_NAMES)[:20]
        values = tree_shap_matrix(model, features)
        self.assertEqual(values.shape, (20, len(STRUCTURAL_FEATURE_NAMES)))
        truth = np.array([0.0, 10.0])
        prediction = np.array([2.0, 10.0])
        parity = np.array([120_000_000.0, 120_000_000.0])
        metrics = regression_metrics(truth, prediction, parity)
        self.assertAlmostEqual(metrics["mae_bps"], 1.0, places=9)
        self.assertGreater(metrics["mae_toman"], 0.0)
        explained = explain_structural_factors(
            model,
            features,
            STRUCTURAL_FEATURE_NAMES,
            np.zeros(20),
            {
                "weekday": np.zeros(20),
                "hour": np.zeros(20),
                "day_of_month": np.ones(20),
            },
            shap_matrix=values,
        )
        self.assertEqual(explained["samples"], 20)
        self.assertEqual(
            sum(row["share_pct"] for row in explained["family_importance"]),
            100.0,
        )

class _DummyConnection:
    """Stand-in for a psycopg2 connection; the streams are patched."""

    closed = False

    def cursor(self):  # pragma: no cover - never reached in these tests
        raise AssertionError("the test must patch the streamer, not query")

    def close(self) -> None:
        self.closed = True


class CliSafetyGuardTests(unittest.TestCase):
    """The research CLI refuses live paths and runs cleanly on synthetic input."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cli = load_cli_module()
        cls.start = aligned_epoch(1_780_000_000)
        cls.offers, cls.ticks = market_streams(
            bars=1_500, start_epoch=cls.start, seed=31_337
        )

    def test_live_and_ambiguous_paths_are_rejected(self) -> None:
        with self.assertRaises(self.cli.OutputPathRejected):
            self.cli.resolve_output_dir("/srv/trading-bot/market-data/models")
        with self.assertRaises(self.cli.OutputPathRejected):
            self.cli.resolve_output_dir(
                "/srv/trading-bot/market-data/models/coin-estimator/v3"
            )
        with self.assertRaises(self.cli.OutputPathRejected):
            self.cli.resolve_output_dir("/srv/trading-bot/market-data/models/x", allow_custom_path=True)
        with self.assertRaises(self.cli.OutputPathRejected):
            self.cli.resolve_output_dir("/tmp/live-models/private-gold")
        with self.assertRaises(self.cli.OutputPathRejected):
            self.cli.resolve_output_dir("   ")
        accepted = self.cli.resolve_output_dir(
            "/srv/trading-bot/market-data/research-models/private-gold-factor-v1"
        )
        self.assertEqual(accepted.name, "private-gold-factor-v1")
        custom = self.cli.resolve_output_dir(
            "/tmp/live-experiment/run-1", allow_custom_path=True
        )
        self.assertEqual(custom.name, "run-1")

    def test_password_is_read_from_file_and_never_printed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            secret_path = Path(directory) / "postgres-password"
            secret_path.write_text("unit-test-secret\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ, {"MARKET_POSTGRES_PASSWORD_FILE": str(secret_path)}
            ):
                self.assertEqual(self.cli.load_market_password(), "unit-test-secret")
            missing = Path(directory) / "missing"
            with mock.patch.dict(
                os.environ, {"MARKET_POSTGRES_PASSWORD_FILE": str(missing)}
            ):
                with self.assertRaises(RuntimeError):
                    self.cli.load_market_password()

    def test_date_bounds_are_utc_aligned(self) -> None:
        lower = self.cli._epoch_bound("2026-01-02", end_of_day=False)
        upper = self.cli._epoch_bound("2026-01-02", end_of_day=True)
        self.assertIsNotNone(lower)
        self.assertIsNotNone(upper)
        assert lower is not None and upper is not None
        self.assertAlmostEqual(
            lower, datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp(), places=6
        )
        self.assertGreater(upper - lower, 86_000.0)
        self.assertIsNone(self.cli._epoch_bound(None, end_of_day=False))
        with self.assertRaises(ValueError):
            self.cli._epoch_bound("not-a-date", end_of_day=False)

    def test_end_to_end_run_writes_only_isolated_research_artifacts(self) -> None:
        import lightgbm as lgb
        import numpy as np

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "research-models" / "private-gold-factor-v1"
            connection = _DummyConnection()
            captured = io.StringIO()
            with mock.patch.object(
                self.cli, "connect_market_archive", return_value=connection
            ):
                with mock.patch.object(
                    self.cli, "stream_scrubbed_offers", return_value=list(self.offers)
                ):
                    with mock.patch.object(
                        self.cli, "stream_external_quotes", return_value=list(self.ticks)
                    ):
                        with contextlib.redirect_stdout(captured):
                            code = self.cli.main(
                                [
                                    "--output-dir",
                                    str(output),
                                    "--n-estimators",
                                    "40",
                                    "--early-stopping-rounds",
                                    "0",
                                    "--shap-max-samples",
                                    "300",
                                    "--n-jobs",
                                    "2",
                                    "--quiet",
                                ]
                            )
            self.assertEqual(code, 0)
            self.assertTrue(connection.closed)
            printed = captured.getvalue().strip().splitlines()
            self.assertTrue(printed)
            summary = json.loads(printed[-1])
            self.assertEqual(summary["status"], "ok")
            self.assertEqual(summary["output_dir"], str(output.resolve()))
            for filename in (
                "factor_discovery_report.json",
                "feature_schema.json",
                "model_a_structural.txt",
                "model_b_nowcast.txt",
                "model_c_forecast15m.txt",
            ):
                self.assertTrue((output / filename).is_file(), msg=filename)
            report = json.loads(
                (output / "factor_discovery_report.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["purged_split"]["embargo_seconds"], DAY)
            self.assertGreaterEqual(
                report["purged_split"]["train_val_gap_seconds"], DAY
            )
            self.assertGreaterEqual(report["purged_split"]["val_test_gap_seconds"], DAY)
            schema = json.loads(
                (output / "feature_schema.json").read_text(encoding="utf-8")
            )
            self.assertEqual(schema["feature_count"]["full"], 77)
            self.assertEqual(schema["feature_count"]["structural"], 69)
            self.assertEqual(
                set(schema["full_feature_names"]), set(FULL_FEATURE_NAMES)
            )
            booster = lgb.Booster(model_file=str(output / "model_a_structural.txt"))
            prediction = booster.predict(
                np.zeros((3, len(STRUCTURAL_FEATURE_NAMES)), dtype=np.float64)
            )
            self.assertEqual(prediction.shape, (3,))
            self.assertNotIn("unit-test-secret", json.dumps(summary))

            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(
                    self.cli.main(
                        ["--output-dir", "/srv/trading-bot/market-data/models/coin-estimator"]
                    ),
                    2,
                )
            self.assertIn("rejected", stderr.getvalue())

    def test_quote_query_separates_wallex_usdt_from_binance_paxg(self) -> None:
        sql = self.cli.QUOTE_QUERY
        self.assertIn("USDT_TOMAN", sql)
        self.assertIn("WALLEX_PUBLIC_API", sql)
        self.assertIn("BINANCE_PAXG_PUBLIC_API", sql)
        self.assertNotIn("('BINANCE_PAXG_PUBLIC_API', 'WALLEX_PUBLIC_API')", sql)

    def test_write_research_artifacts_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            offers, ticks = self.offers, self.ticks
            dataset = build_causal_bar_dataset(offers, ticks)
            result = train_and_explain_factor_models(
                dataset,
                n_estimators=20,
                early_stopping_rounds=0,
                shap_max_samples=100,
                run_walk_forward=False,
                n_jobs=2,
            )
            first = write_research_artifacts(directory, result)
            second = write_research_artifacts(directory, result)
            self.assertEqual(sorted(first), sorted(second))
            for path in first.values():
                self.assertTrue(Path(path).is_file(), msg=path)


if __name__ == "__main__":
    unittest.main()
