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
    ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES,
    CAUSAL_AUTOREGRESSIVE_STATE_FEATURES,
    EMAMI_COIN_OUNCES,
    EXOGENOUS_STRUCTURAL_FEATURE_NAMES,
    FAMILY_FEATURE_NAMES,
    FEATURE_FAMILIES,
    FEATURE_FAMILY_MAP,
    FORWARD_HORIZONS,
    FULL_FEATURE_NAMES,
    MESGHAL_705_FINE_GRAMS,
    MICRO_PULSE_AND_IGNITION_FEATURES,
    MULTI_SCALE_HORIZON_STATE_FEATURES,
    OUNCE_TO_MESGHAL_705,
    STRUCTURAL_FAMILIES,
    STRUCTURAL_FEATURE_NAMES,
    SUBMARKET_KEYS,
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
    price_ending_bucket,
    tehran_datetime,
)
from core.market_intelligence.private_gold_factor_model import (
    DEFAULT_EMBARGO_SECONDS,
    HORIZON_SPECS,
    PurgedSplit,
    analyze_forensic_pulses,
    artifact_filename,
    design_matrix,
    explain_structural_factors,
    purged_chronological_split,
    regression_metrics,
    train_and_explain_factor_models,
    train_multi_horizon_models,
    train_submarket_spread_models,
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


def syndicate_stream(
    *,
    days: int,
    start_epoch: int,
    flip_day: int = 10,
    jump_bps: float = 35.0,
    submarkets: bool = True,
) -> tuple[list[ScrubbedOfferTick], list[ExternalQuoteTick]]:
    """Deterministic syndicate fixture with a code flip on ``flip_day``.

    Motif ``X`` (``PAPER_SWIM TOMORROW BUY lot=3 end=80k``) is followed by a
    jump of ``+jump_bps * m`` for the first ``flip_day`` days and ``-jump_bps *
    m`` afterwards; motif ``Y`` (``PAPER_NORMAL TOMORROW SELL lot=2 end=90k``)
    mirrors it with the opposite sign.  ``m`` varies by hour inside every day, so
    a *demeaned* return series still carries a sign that can be learned.

    The six submarkets are quoted at deterministic offsets of the reference
    price whenever ``submarkets`` is enabled, which is what the submarket spread
    models and the forensic analyzer consume.
    """

    offers: list[ScrubbedOfferTick] = []
    ticks: list[ExternalQuoteTick] = []
    xau = 3_400.0
    herat = 118_000.0
    base_parity = parity_price_toman(xau, herat)
    path_bps = 0.0
    buckets = int(days) * 288
    for index in range(buckets):
        t = start_epoch + index * 300
        day = index // 288
        hour = index // 12
        magnitude = 1.0 + 0.5 * math.sin(hour * 0.7)
        premium = 0.0015 + 0.0040 * math.sin(index / 50.0)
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
        price = base_parity * math.exp(path_bps / 10_000.0)
        rounded = int(round(price / 100_000.0)) * 100_000
        occurred = t - 240
        offers.append(_offer(occurred, side="BUY", price=rounded, quantity=1.0))
        offers.append(
            _offer(occurred + 120, side="SELL", price=rounded, quantity=1.0)
        )
        if submarkets:
            offsets = {
                "PAPER_NORMAL_TODAY": 6.0 * premium * 10_000.0,
                "PHYSICAL_TODAY": 4.0 * premium * 10_000.0 + 2.0,
                "PHYSICAL_TOMORROW": -3.0 * premium * 10_000.0,
                "PAPER_SWIM_TOMORROW": 8.0 * premium * 10_000.0 - 1.0,
                "PAPER_REVERSE_TOMORROW_BUY": 2.0 * premium * 10_000.0,
                "PAPER_REVERSE_TOMORROW_SELL": -2.0 * premium * 10_000.0,
            }
            selectors = {
                "PAPER_NORMAL_TODAY": ("PAPER_NORMAL", "TODAY", "BUY"),
                "PHYSICAL_TODAY": ("PHYSICAL", "TODAY", "BUY"),
                "PHYSICAL_TOMORROW": ("PHYSICAL", "TOMORROW", "SELL"),
                "PAPER_SWIM_TOMORROW": ("PAPER_SWIM", "TOMORROW", "SELL"),
                "PAPER_REVERSE_TOMORROW_BUY": ("PAPER_REVERSE", "TOMORROW", "BUY"),
                "PAPER_REVERSE_TOMORROW_SELL": ("PAPER_REVERSE", "TOMORROW", "SELL"),
            }
            for offset_index, (key, (form, settlement, side)) in enumerate(
                selectors.items()
            ):
                shifted = price * math.exp(offsets[key] / 10_000.0)
                offers.append(
                    _offer(
                        occurred + 30 + offset_index * 20,
                        trade_form=form,
                        settlement=settlement,
                        side=side,
                        price=int(round(shifted)),
                        quantity=float(2 + (offset_index % 2)),
                        eligible=False,
                        available_offset=10,
                    )
                )
        # The jump is applied *after* the motif's own bucket price, so the motif
        # bucket itself carries the forward move.
        if index % 24 == 9:
            # Persistent (never rotating) whale code: it lifts the price for
            # 20 minutes and is neutralised 4 buckets later, so the 15m excess is
            # durably positive without producing a daily drift.
            whale_price = int(round(price / 100_000.0)) * 100_000
            for _ in range(4):
                offers.append(
                    _offer(
                        occurred + 220,
                        trade_form="PHYSICAL",
                        settlement="TOMORROW",
                        side="BUY",
                        price=whale_price,
                        quantity=3.0,
                        eligible=False,
                        available_offset=10,
                    )
                )
            path_bps += 12.0 * magnitude
        elif index % 24 == 13:
            path_bps -= 12.0 * magnitude
        if index % 12 == 0:
            direction = 1.0 if day < flip_day else -1.0
            path_bps += direction * jump_bps * magnitude
            swim_price = int(price // 100_000) * 100_000 + 80_000
            for _ in range(5):
                offers.append(
                    _offer(
                        occurred + 200,
                        trade_form="PAPER_SWIM",
                        settlement="TOMORROW",
                        side="BUY",
                        price=swim_price,
                        quantity=3.0,
                        eligible=False,
                        available_offset=10,
                    )
                )
        elif index % 12 == 6:
            direction = -1.0 if day < flip_day else 1.0
            path_bps += direction * jump_bps * magnitude
            normal_price = int(price // 100_000) * 100_000 + 90_000
            for _ in range(3):
                offers.append(
                    _offer(
                        occurred + 210,
                        trade_form="PAPER_NORMAL",
                        settlement="TOMORROW",
                        side="SELL",
                        price=normal_price,
                        quantity=2.0,
                        eligible=True,
                        available_offset=10,
                    )
                )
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
        self.assertEqual(len(FULL_FEATURE_NAMES), 117)
        self.assertEqual(
            len(FULL_FEATURE_NAMES),
            len(STRUCTURAL_FEATURE_NAMES)
            + len(MICRO_PULSE_AND_IGNITION_FEATURES)
            + len(ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES)
            + len(MULTI_SCALE_HORIZON_STATE_FEATURES)
            + len(CAUSAL_AUTOREGRESSIVE_STATE_FEATURES),
        )
        for family in FEATURE_FAMILIES:
            members = FAMILY_FEATURE_NAMES[family]
            self.assertTrue(members, msg=f"empty family {family}")
            for name in members:
                self.assertEqual(FEATURE_FAMILY_MAP[name], family)
        for name in CAUSAL_AUTOREGRESSIVE_STATE_FEATURES:
            self.assertNotIn(name, STRUCTURAL_FEATURE_NAMES)
        # Families 9-11 are lagged channel state, never part of Model A.
        self.assertEqual(
            set(FEATURE_FAMILIES[:-4]), set(STRUCTURAL_FAMILIES)
        )
        for name in (
            MICRO_PULSE_AND_IGNITION_FEATURES
            + ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES
            + MULTI_SCALE_HORIZON_STATE_FEATURES
        ):
            self.assertNotIn(name, STRUCTURAL_FEATURE_NAMES)
            self.assertNotIn(name, EXOGENOUS_STRUCTURAL_FEATURE_NAMES)

    def test_bar_envelope_is_half_open(self) -> None:
        base = 1_780_000_200
        self.assertEqual(bar_end_epoch(base), base + 300)
        self.assertEqual(bar_end_epoch(base + 299), base + 300)
        self.assertEqual(bar_end_epoch(base + 300), base + 600)
        self.assertEqual(effective_known_epoch(10.0, 4.0), 10.0)
        self.assertEqual(effective_known_epoch(4.0, 10.0), 10.0)

    def test_gram_weight_note_defaults_and_odd_gram_counting(self) -> None:
        start = aligned_epoch(1_780_000_000)
        offers, ticks = market_streams(bars=90, start_epoch=start, seed=808)
        self.assertIsNone(offers[0].gram_weight_note)
        odd_codes = []
        for index in range(45):
            occurred = start + 30 * BAR_STEP + index
            odd_codes.append(
                ScrubbedOfferTick(
                    occurred_epoch=float(occurred),
                    available_epoch=float(occurred + 5),
                    trade_form="PHYSICAL",
                    settlement="TODAY",
                    side="BUY",
                    clean_price_toman=118_000_000,
                    quantity=2.0,
                    scrub_status="CLEAN",
                    is_ml_spot_eligible=False,
                    gram_weight_note=130,
                )
            )
        even_codes = [
            ScrubbedOfferTick(
                occurred_epoch=float(start + 60 * BAR_STEP + index),
                available_epoch=float(start + 60 * BAR_STEP + index + 5),
                trade_form="PHYSICAL",
                settlement="TODAY",
                side="BUY",
                clean_price_toman=118_000_000,
                quantity=2.0,
                scrub_status="CLEAN",
                is_ml_spot_eligible=False,
                gram_weight_note=200,
            )
            for index in range(45)
        ]
        dataset = build_causal_bar_dataset(
            list(offers) + odd_codes + even_codes, ticks
        )
        counts = dataset.feature("odd_gram_code_count_60m")
        self.assertTrue(counts)
        self.assertEqual(max(counts), 45.0)
        self.assertTrue(all(value >= 0.0 for value in counts))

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
        self.assertEqual(families, set(STRUCTURAL_FAMILIES))
        self.assertGreater(self.discovery["samples"], 100)

    def test_walk_forward_stability_is_reported(self) -> None:
        stability = self.report["walk_forward_cv_stability"]
        self.assertGreaterEqual(len(stability["folds"]), 2)
        self.assertIsNotNone(stability["mean_rank_correlation"])
        for fold in stability["folds"]:
            self.assertIn("family_share_pct", fold)
            self.assertEqual(
                set(fold["family_share_pct"]), set(STRUCTURAL_FAMILIES)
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
            self.assertEqual(schema["feature_count"]["full"], 117)
            self.assertEqual(schema["feature_count"]["structural"], 69)
            self.assertEqual(
                set(schema["full_feature_names"]), set(FULL_FEATURE_NAMES)
            )
            for name in (
                MICRO_PULSE_AND_IGNITION_FEATURES
                + ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES
                + MULTI_SCALE_HORIZON_STATE_FEATURES
            ):
                self.assertIn(name, schema["full_feature_names"])
            self.assertEqual(
                set(schema["targets"]["submarket_spread_bps"]), set(SUBMARKET_KEYS)
            )
            self.assertEqual(
                set(schema["targets"]["forward_basis_change_bps"]),
                {name for name, _, _ in FORWARD_HORIZONS},
            )
            self.assertTrue((output / "model_forecast_15m.txt").is_file())
            self.assertTrue((output / "model_price_ret_15m.txt").is_file())
            self.assertIn(
                "horizons", report["multi_horizon_models"]
            )
            self.assertIn("submarkets", report["submarket_spread_models"])
            self.assertIn(
                "persistent_abnormal_motifs",
                report["forensic_syndicate_pulse_report"],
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

    def test_gram_codes_are_parsed_only_when_requested(self) -> None:
        self.assertEqual(self.cli.extract_gram_weight_note("توضیحات: ۱۳۰ گرم"), 130)
        self.assertEqual(self.cli.extract_gram_weight_note("650گرم"), 650)
        self.assertEqual(self.cli.extract_gram_weight_note("250 گرم"), 250)
        self.assertIsNone(self.cli.extract_gram_weight_note("بدون توضیح"))
        self.assertIsNone(self.cli.extract_gram_weight_note(None))
        self.assertIsNone(self.cli.extract_gram_weight_note("۹۹۹۹۹۹ گرم"))
        # The optional statement joins the encrypted research raw message; the
        # default fast statement never touches it.
        self.assertIn("research_raw_messages", self.cli.GRAM_OFFER_QUERY)
        self.assertNotIn("research_raw_messages", self.cli.OFFER_QUERY)
        parser = self.cli.build_parser()
        args = parser.parse_args(["--output-dir", "/tmp/research", "--with-raw-gram-codes"])
        self.assertTrue(args.with_raw_gram_codes)
        default_args = parser.parse_args(["--output-dir", "/tmp/research"])
        self.assertFalse(default_args.with_raw_gram_codes)

    def test_raw_gram_stream_attaches_the_parsed_weight(self) -> None:
        base_epoch = self.start

        class _Decryptor:
            def decrypt(self, envelope, *, stored_key_id=None):
                self.keys = (envelope, stored_key_id)
                return "توضیحات: ۱۳۰ گرم"

        class _Cursor:
            itersize = 0

            def execute(self, statement, parameters):
                self.statement = statement

            def __iter__(self):
                return iter(
                    [
                        (
                            base_epoch,
                            base_epoch + 5,
                            "PAPER_NORMAL",
                            "TOMORROW",
                            "BUY",
                            118_000_000,
                            2,
                            "CLEAN",
                            True,
                            None,
                            b"envelope",
                            "market-research:v1",
                        )
                    ]
                )

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _Connection:
            def cursor(self):
                return _Cursor()

        ticks = list(
            self.cli.stream_scrubbed_offers(
                _Connection(),
                with_raw_gram_codes=True,
                decryptor=_Decryptor(),
            )
        )
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0].gram_weight_note, 130)
        plain = list(self.cli.stream_scrubbed_offers(_Connection()))
        self.assertIsNone(plain[0].gram_weight_note)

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


class Family10ZeroLookaheadTests(unittest.TestCase):
    """Bit-for-bit proof that the adaptive motif ledger never peeks forward."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.start = aligned_epoch(1_780_000_000)
        cls.offers, cls.ticks = syndicate_stream(
            days=6, start_epoch=cls.start, submarkets=False
        )
        cls.cutoff = cls.start + 4 * DAY
        cls.baseline = build_causal_bar_dataset(cls.offers, cls.ticks)
        cls.known = [offer for offer in cls.offers if offer.available_epoch <= cls.cutoff]
        cls.known_ticks = [
            tick for tick in cls.ticks if tick.available_epoch <= cls.cutoff
        ]

    def _features_until(self, dataset, cutoff: int, names) -> dict[str, dict[int, float]]:
        keep = [
            index
            for index, epoch in enumerate(dataset.bar_end_epoch)
            if epoch <= cutoff
        ]
        return {
            name: {
                dataset.bar_end_epoch[index]: dataset.feature(name)[index]
                for index in keep
            }
            for name in names
        }

    def _assert_same_by_epoch(
        self, base: dict, other: dict, label: str
    ) -> None:
        for name, series in base.items():
            observed = other[name]
            self.assertEqual(
                set(series) - set(observed),
                set(),
                msg=f"{label} dropped bars for {name}",
            )
            mismatches = [
                epoch
                for epoch, value in series.items()
                if observed[epoch] != value
            ]
            self.assertEqual(
                mismatches,
                [],
                msg=f"{label} moved {name} at {mismatches[:3]}",
            )

    def test_future_offers_and_shocks_cannot_move_family10_or_family11(self) -> None:
        names = (
            ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES
            + MULTI_SCALE_HORIZON_STATE_FEATURES
        )
        truncated = build_causal_bar_dataset(self.known, self.known_ticks)
        future_offers: list[ScrubbedOfferTick] = []
        future_ticks: list[ExternalQuoteTick] = []
        for step in range(1, 49):
            t = self.cutoff + step * BAR_STEP
            future_ticks.append(ExternalQuoteTick(t - 150, t - 150, "XAUUSD", 9_000.0))
            future_ticks.append(
                ExternalQuoteTick(t - 120, t - 120, "HERAT_TOMORROW", 9_000_000.0)
            )
            future_offers.append(
                _offer(
                    t - 120,
                    trade_form="PAPER_SWIM",
                    side="BUY",
                    price=1_500_000_000,
                    quantity=3.0,
                    available_offset=5,
                )
            )
            future_offers.append(
                _offer(
                    t - 60,
                    trade_form="PAPER_NORMAL",
                    side="SELL",
                    price=1_700_000_000,
                    quantity=2.0,
                    available_offset=5,
                )
            )
        corrupted = build_causal_bar_dataset(
            list(self.offers) + future_offers, list(self.ticks) + future_ticks
        )

        base = self._features_until(self.baseline, self.cutoff, names)
        self.assertTrue(base["adaptive_pulse_2d_15m_bps"])
        self.assertTrue(
            any(value != 0.0 for value in base["adaptive_pulse_2d_15m_bps"].values()),
            msg="the adaptive pulse must be live before the cutoff",
        )
        for label, other in (("truncated", truncated), ("corrupted", corrupted)):
            observed = self._features_until(other, self.cutoff, names)
            self._assert_same_by_epoch(base, observed, label)

    def test_unmatured_outcome_window_cannot_move_the_motif_ledger(self) -> None:
        """Offers inside ``(T - 300, T]`` have ``u + 900 > T - 300`` unmatured."""

        unmatured_offers = []
        for offset in range(1, 6):
            occurred = self.cutoff - 300 + offset * 50
            unmatured_offers.append(
                _offer(
                    occurred,
                    trade_form="PAPER_REVERSE",
                    settlement="TOMORROW",
                    side="BUY",
                    price=1_234_567_000,
                    quantity=3.0,
                    available_offset=5,
                )
            )
            unmatured_offers.append(
                _offer(
                    occurred + 20,
                    trade_form="PAPER_NORMAL",
                    side="SELL",
                    price=987_654_000,
                    quantity=2.0,
                    available_offset=5,
                )
            )
        # Each offer is *not* knowable by ``T_mid - 300`` and its own bucket's
        # ``u + 900`` outcome can only mature after the compared bars.
        for offer in unmatured_offers:
            self.assertGreater(offer.available_epoch, self.cutoff - 300)
            self.assertGreater(
                bar_end_epoch(offer.occurred_epoch) + 900, self.cutoff - 300
            )
        perturbed = build_causal_bar_dataset(
            list(self.offers) + unmatured_offers, list(self.ticks)
        )
        names = ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES
        boundary = self.cutoff - BAR_STEP
        base = self._features_until(self.baseline, boundary, names)
        observed = self._features_until(perturbed, boundary, names)
        # Every compared bar is fully determined by data known at ``T - 300``.
        self._assert_same_by_epoch(base, observed, "unmatured-outcome")


class RotatingSyndicateCodeTests(unittest.TestCase):
    """The adaptive ledger must follow a syndicate code flip without peeking."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.start = aligned_epoch(1_780_000_000)
        offers, ticks = syndicate_stream(days=20, start_epoch=cls.start)
        cls.offers = offers
        cls.dataset = build_causal_bar_dataset(offers, ticks)
        cls.epochs = cls.dataset.bar_end_epoch

    def _mean(self, name: str, low_day: float, high_day: float) -> float:
        values = [
            value
            for epoch, value in zip(self.epochs, self.dataset.feature(name))
            if low_day <= (epoch - self.start) / DAY < high_day and value != 0.0
        ]
        self.assertTrue(values, msg=f"no live {name} in days {low_day}-{high_day}")
        return sum(values) / len(values)

    def test_adaptive_weight_flips_after_the_day_eleven_code_swap(self) -> None:
        pre = self._mean("adaptive_pulse_2d_15m_bps", 1.0, 9.0)
        post = self._mean("adaptive_pulse_2d_15m_bps", 16.0, 20.0)
        self.assertGreater(pre, 0.2, msg=f"pre-flip pulse was {pre}")
        self.assertLess(post, -0.2, msg=f"post-flip pulse was {post}")
        self.assertGreater(pre - post, 0.6)

        pre_7d = self._mean("adaptive_pulse_7d_15m_bps", 1.0, 9.0)
        post_7d = self._mean("adaptive_pulse_7d_15m_bps", 16.0, 20.0)
        self.assertGreater(pre_7d, post_7d + 0.2)
        pre_21d = self._mean("adaptive_pulse_21d_15m_bps", 1.0, 9.0)
        post_21d = self._mean("adaptive_pulse_21d_15m_bps", 16.0, 20.0)
        self.assertGreater(pre_21d, post_21d)

    def test_regime_churn_spikes_right_after_the_flip(self) -> None:
        quiet = self._mean("adaptive_regime_churn_2d_vs_21d", 2.0, 6.0)
        spike = self._mean("adaptive_regime_churn_2d_vs_21d", 11.0, 14.0)
        self.assertLess(quiet, 0.1)
        self.assertGreater(spike, 0.2)
        self.assertGreater(spike, 3.0 * quiet)
        for value in self.dataset.feature("adaptive_regime_churn_2d_vs_21d"):
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 2.0)

    def test_ledger_only_tracks_matured_motifs(self) -> None:
        counts = [
            value
            for value in self.dataset.feature("adaptive_matured_motif_count")
            if value > 0
        ]
        self.assertTrue(counts)
        # The first bars cannot know any motif outcome: 15m needs u + 900 <= t - 300.
        first = self.dataset.feature("adaptive_matured_motif_count")[:4]
        self.assertEqual(set(first), {0.0})


class HorizonEmbargoTests(unittest.TestCase):
    """Every horizon re-splits with its own embargo and never leaks a label."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.start = aligned_epoch(1_780_000_000)
        offers, ticks = market_streams(
            bars=70 * 288, start_epoch=cls.start, seed=5_151
        )
        cls.dataset = build_causal_bar_dataset(offers, ticks)
        cls.result = train_multi_horizon_models(
            cls.dataset, n_estimators=20, early_stopping_rounds=0, n_jobs=2
        )
        cls.report = cls.result["report"]

    def test_every_horizon_trains_with_a_horizon_specific_embargo(self) -> None:
        import numpy as np

        epochs = np.asarray(self.dataset.bar_end_epoch, dtype=np.int64)
        for horizon, spec in HORIZON_SPECS.items():
            horizon_seconds, embargo_seconds = spec[0], spec[1]
            block = self.report["horizons"][horizon]
            self.assertTrue(block["enabled"], msg=f"{horizon} was skipped")
            self.assertEqual(block["horizon_seconds"], horizon_seconds)
            self.assertEqual(block["embargo_seconds"], embargo_seconds)
            self.assertGreaterEqual(block["embargo_seconds"], horizon_seconds)
            self.assertGreater(block["test_rows"], 0)
            train, val, test = purged_chronological_split(
                epochs, embargo_seconds=embargo_seconds
            )
            self.assertGreaterEqual(
                int(epochs[val[0]]) - int(epochs[train[-1]]), embargo_seconds
            )
            self.assertGreaterEqual(
                int(epochs[test[0]]) - int(epochs[val[-1]]), embargo_seconds
            )
            self.assertLessEqual(
                int(epochs[train[-1]]) + horizon_seconds, int(epochs[val[0]])
            )
            self.assertLessEqual(
                int(epochs[val[-1]]) + horizon_seconds, int(epochs[test[0]])
            )
            self.assertTrue(block["embargo_at_least_horizon"])
            self.assertTrue(block["train_label_clears_val_start"])
            self.assertTrue(block["val_label_clears_test_start"])
            self.assertIn(f"model_forecast_{horizon}", self.result["models"])
            self.assertIn(f"model_price_ret_{horizon}", self.result["models"])
            for target in ("basis_change", "price_return"):
                payload = block[target]
                self.assertGreater(payload["rows"], 0)
                self.assertGreaterEqual(payload["mae_bps"], 0.0)
                self.assertTrue(payload["top_leading_predictors"])
                self.assertLessEqual(len(payload["top_leading_predictors"]), 12)
        self.assertEqual(set(self.report["trained_horizons"]), set(HORIZON_SPECS))

    def test_short_history_skips_the_seven_day_horizon_gracefully(self) -> None:
        offers, ticks = market_streams(
            bars=5 * 288, start_epoch=self.start + 90 * DAY, seed=4_321
        )
        dataset = build_causal_bar_dataset(offers, ticks)
        result = train_multi_horizon_models(
            dataset, n_estimators=10, early_stopping_rounds=0, n_jobs=1
        )
        block = result["report"]["horizons"]["7d"]
        self.assertFalse(block["enabled"])
        self.assertEqual(
            block["skipped_reason"], "history_span_shorter_than_7d_embargo"
        )
        self.assertNotIn("model_forecast_7d", result["models"])


class SubmarketAndForensicPulseTests(unittest.TestCase):
    """Submarket spread models and the forensic syndicate-pulse analyzer."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.start = aligned_epoch(1_780_000_000)
        cls.offers, cls.ticks = syndicate_stream(days=20, start_epoch=cls.start)
        cls.dataset = build_causal_bar_dataset(cls.offers, cls.ticks)
        cls.submarket = train_submarket_spread_models(
            cls.dataset, n_estimators=20, early_stopping_rounds=0, n_jobs=2
        )
        cls.forensic = analyze_forensic_pulses(
            cls.offers, cls.dataset, min_occurrences=250, block_days=5
        )

    def test_submarket_targets_cover_all_six_books(self) -> None:
        import numpy as np

        self.assertEqual(set(self.dataset.submarket_spread_bps), set(SUBMARKET_KEYS))
        for key in SUBMARKET_KEYS:
            values = self.dataset.submarket_spread(key)
            self.assertEqual(len(values), len(self.dataset))
            finite = [value for value in values if math.isfinite(value)]
            self.assertTrue(finite, msg=f"no {key} spread was emitted")
            self.assertTrue(all(abs(value) < 5_000.0 for value in finite))
        spread = self.dataset.submarket_spread("PAPER_NORMAL_TODAY")
        finite = np.asarray([value for value in spread if math.isfinite(value)])
        self.assertGreater(float(np.mean(finite)), 0.0)

    def test_submarket_models_report_out_of_sample_error(self) -> None:
        report = self.submarket["report"]
        self.assertEqual(set(report["submarkets"]), set(SUBMARKET_KEYS))
        trained = 0
        for key, block in report["submarkets"].items():
            self.assertTrue(block["enabled"], msg=f"{key} was skipped")
            self.assertGreater(block["observed_rows"], 100)
            self.assertGreaterEqual(block["mae_bps"], 0.0)
            self.assertGreater(block["mae_toman"], 0.0)
            self.assertIsNotNone(block["median_spread_bps"])
            if key in report["trained_submarkets"]:
                trained += 1
                self.assertIn(f"submarket_{key}", self.submarket["models"])
                self.assertEqual(
                    artifact_filename(f"submarket_{key}"), f"submarket_{key}.txt"
                )
        self.assertGreaterEqual(trained, 4)


    def test_persistent_and_rotating_forensic_motifs(self) -> None:
        self.assertTrue(self.forensic["enabled"])
        persistent = self.forensic["persistent_abnormal_motifs"]
        self.assertTrue(persistent)
        allowed = {
            "WHALE_BUY_IGNITION",
            "CONTRARIAN_SELL_TRAP_OR_SPOOF",
            "ODD_DIGIT_CODE",
            "CASH_LIQUIDATION",
            "OTHER",
        }
        for row in persistent:
            self.assertIn(row["classification"], allowed)
            self.assertGreaterEqual(row["occurrences"], 250)
            self.assertAlmostEqual(
                row["abs_t_stat"],
                max(abs(row["t_stat_15m"]), abs(row["t_stat_2h"])),
                places=9,
            )
        whale = [
            row for row in persistent if row["classification"] == "WHALE_BUY_IGNITION"
        ]
        self.assertTrue(whale, msg="the planted whale code was not recovered")
        self.assertGreater(max(row["t_stat_15m"] for row in whale), 3.0)

        rotating = self.forensic["rotating_regime_motifs"]
        self.assertTrue(rotating)
        for row in rotating:
            self.assertGreaterEqual(row["max_5d_tstat"], 3.0)
            self.assertLessEqual(row["min_5d_tstat"], -3.0)
            self.assertTrue(row["active_windows"])
            for window in row["active_windows"]:
                self.assertRegex(window["jalali_start_date"], r"^\d{4}-\d{2}-\d{2}$")
                self.assertRegex(window["jalali_end_date"], r"^\d{4}-\d{2}-\d{2}$")
                self.assertGreater(window["count"], 0)
        labels = [row["motif"] for row in rotating]
        self.assertIn("PAPER_SWIM|TOMORROW|BUY|lot=3|end=80k", labels)
        self.assertIn("PAPER_NORMAL|TOMORROW|SELL|lot=2|end=90k", labels)

    def test_silent_ignition_audit_splits_persisted_and_reverted(self) -> None:
        audit = self.forensic["silent_ignition_audit"]
        self.assertTrue(audit["enabled"])
        self.assertEqual(audit["threshold_bps"], 20.0)
        self.assertGreater(audit["candidate_bars"], 0)
        self.assertGreater(audit["reverted_within_2h_bars"], 0)
        self.assertGreaterEqual(audit["persisted_bars"], 0)
        for key in ("persisted_share_pct", "reverted_share_pct"):
            self.assertGreaterEqual(audit[key], 0.0)
            self.assertLessEqual(audit[key], 100.0)
        self.assertGreater(audit["mean_abs_ignition_bps"], 20.0)
        self.assertTrue(audit["examples"])
        first = audit["examples"][0]
        self.assertRegex(first["jalali_date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertGreaterEqual(abs(first["ignition_bps"]), 20.0)

    def test_report_writes_every_v2_booster(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = train_and_explain_factor_models(
                self.dataset,
                n_estimators=20,
                early_stopping_rounds=0,
                shap_max_samples=100,
                run_walk_forward=False,
                n_jobs=2,
                offers=self.offers,
            )
            written = write_research_artifacts(directory, result)
            self.assertIn("model_forecast_15m", written)
            self.assertIn("model_price_ret_1d", written)
            self.assertNotIn("model_forecast_7d", written)
            self.assertEqual(
                result["report"]["multi_horizon_models"]["horizons"]["7d"][
                    "skipped_reason"
                ],
                "history_span_shorter_than_7d_embargo",
            )
            self.assertTrue(
                any(key.startswith("submarket_") for key in written),
                msg=f"no submarket booster written: {sorted(written)}",
            )
            report = json.loads(Path(written["report"]).read_text(encoding="utf-8"))
            self.assertTrue(report["multi_horizon_models"]["horizons"])
            self.assertTrue(report["forensic_syndicate_pulse_report"]["enabled"])
            self.assertEqual(
                report["feature_schema"]["feature_count"]["full"],
                len(FULL_FEATURE_NAMES),
            )


class DomainScaleAndWindowRegressionTests(unittest.TestCase):
    """Regression guards for Toman 10k endings, same-book crosses, and 24h windows."""

    def test_toman_price_ending_buckets_use_hundred_thousand_scale(self) -> None:
        self.assertEqual(price_ending_bucket(113_500_000), 0)
        self.assertEqual(price_ending_bucket(113_530_000), 3)
        self.assertEqual(price_ending_bucket(113_550_000), 5)
        self.assertEqual(price_ending_bucket(113_580_000), 8)
        self.assertEqual(price_ending_bucket(113_590_000), 9)
        self.assertEqual(price_ending_bucket(113_505_000), 10)
        self.assertEqual(price_ending_bucket(0), 11)

    def test_crossed_book_is_scoped_within_submarket_and_cum_ofi_spans_24h(self) -> None:
        start = aligned_epoch(1_780_000_000)
        offers: list[ScrubbedOfferTick] = []
        ticks: list[ExternalQuoteTick] = []
        base_price = int(round(parity_price_toman(3_500.0, 270_000.0) / 100_000.0)) * 100_000
        for idx in range(320):
            t = start + idx * BAR_STEP
            ticks.append(ExternalQuoteTick(float(t), float(t), "XAUUSD", 3_500.0))
            ticks.append(ExternalQuoteTick(float(t), float(t), "HERAT_TOMORROW", 270_000.0))
            occurred = t - 200
            if idx == 10:
                # Net +3.0 buy pulse at bar 10: must remain in cum_ofi_qty_24h at bar 100 (8h later),
                # and expire after bar 299 (>24h later).
                offers.append(_offer(occurred, side="BUY", price=base_price, quantity=3.0))
                offers.append(_offer(occurred + 20, side="BUY", price=base_price, quantity=1.0))
                offers.append(_offer(occurred + 40, side="SELL", price=base_price + 100_000, quantity=1.0))
            elif idx == 20:
                # Discounted PHYSICAL TODAY SELL below PAPER_NORMAL TOMORROW BUY is NOT a crossed book.
                offers.append(
                    _offer(
                        occurred,
                        trade_form="PHYSICAL",
                        settlement="TODAY",
                        side="SELL",
                        price=base_price - 300_000,
                        quantity=1.0,
                        eligible=False,
                    )
                )
                offers.append(_offer(occurred + 20, side="BUY", price=base_price, quantity=1.0))
                offers.append(_offer(occurred + 40, side="SELL", price=base_price + 100_000, quantity=1.0))
            else:
                offers.append(_offer(occurred, side="BUY", price=base_price, quantity=1.0))
                offers.append(_offer(occurred + 30, side="SELL", price=base_price + 100_000, quantity=1.0))
        ds = build_causal_bar_dataset(offers, ticks)
        self.assertEqual(len(ds), 320)
        # Bar 21 follows bar 20; cross-submarket quote must not trigger crossed_book_count_15m.
        self.assertEqual(ds.feature("crossed_book_count_15m")[21], 0.0)
        # 8h after bar 10 (bar 106), cum_ofi_qty_24h retains both bar 10 (+3.0) and bar 20 (-1.0) = +2.0!
        self.assertAlmostEqual(ds.feature("cum_ofi_qty_24h")[106], 2.0, places=6)
        # >24h after both bar 10 and bar 20 (bar 315), both pulses have cleanly retired!
        self.assertAlmostEqual(ds.feature("cum_ofi_qty_24h")[315], 0.0, places=6)


if __name__ == "__main__":
    unittest.main()
