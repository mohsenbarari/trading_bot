"""Generate point-in-time candidates from normalized market records."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations, pairwise
import math
from typing import Sequence

import numpy as np

from core.market_intelligence.private_gold_factor_features import (
    BPS,
    EXTERNAL_PRICE_BOUNDS,
    ExternalQuoteTick,
    ScrubbedOfferTick,
    bar_end_epoch,
)


Book = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class BookSeed:
    """The newest known price of one concrete book at a replay boundary."""

    trade_form: str
    settlement: str
    side: str
    clean_price_toman: float
    occurred_epoch: float
    available_epoch: float

    @property
    def effective_known_epoch(self) -> float:
        return max(self.occurred_epoch, self.available_epoch)

    @property
    def book(self) -> Book:
        return (self.trade_form, self.settlement, self.side)

    @property
    def event(self) -> tuple[float, float]:
        return (self.occurred_epoch, self.effective_known_epoch)


def _seed_valid(row: tuple[float, float, float]) -> bool:
    return all(math.isfinite(value) for value in row)


def extract_book_seeds(
    offers: Sequence[ScrubbedOfferTick], *, before_epoch: float
) -> tuple[BookSeed, ...]:
    """Keep the newest usable mark of every book known at ``before_epoch``.

    A rolling tail cache starts mid-history; these seeds let the rebuilt book
    marks carry the last valid quote of thin books that posted before the cache.
    """

    boundary = float(before_epoch)
    winners: dict[Book, BookSeed] = {}
    for offer in offers:
        price = offer.clean_price_toman
        if (
            not offer.is_ml_spot_eligible
            or price is None
            or not math.isfinite(price)
            or price <= 0
            or offer.side == "ALL"
            or not _seed_valid((float(price), offer.occurred_epoch, offer.effective_known_epoch))
            or offer.occurred_epoch > boundary
            or offer.effective_known_epoch > boundary
        ):
            continue
        seed = BookSeed(
            offer.trade_form, offer.settlement, offer.side,
            float(price), float(offer.occurred_epoch), float(offer.available_epoch),
        )
        current = winners.get(seed.book)
        if current is None or seed.event > current.event:
            winners[seed.book] = seed
    return tuple(winners[key] for key in sorted(winners))

BOOK_FORMS_FA = {
    "PAPER_NORMAL": "کاغذ", "PHYSICAL": "فیزیکال",
    "PAPER_SWIM": "شنا", "PAPER_REVERSE": "معکوس",
}
BOOK_TERMS_FA = {"TODAY": "روز", "TOMORROW": "فردا", "CASH": "نقد"}
BOOK_SIDES_FA = {"BUY": "خرید", "SELL": "فروش", "ALL": ""}
QUOTE_LABELS_FA = {
    "herat_selected": "هراتِ مرجع", "herat_today": "هرات روز", "herat": "هرات فردا",
    "herat_unspecified": "هرات با تسویهٔ نامشخص",
    "usdt": "تتر", "paxg": "پکس‌گلد", "xau": "اونس", "union": "مظنهٔ اتحادیه",
    "aggregate": "مظنهٔ تجمیعی آب‌شده", "coin_imam": "سکهٔ امامی",
}
QUOTE_PAIRS = (
    ("herat", "herat_today"), ("usdt", "herat_selected"), ("usdt", "herat_today"),
    ("usdt", "herat"), ("usdt", "herat_unspecified"), ("herat_unspecified", "herat_selected"), ("paxg", "xau"),
    ("aggregate", "union"),
)


def _book_label(book: Book) -> str:
    form, term, side = book
    return " ".join(
        text for text in (BOOK_FORMS_FA.get(form, form), BOOK_TERMS_FA.get(term, term),
                          BOOK_SIDES_FA.get(side, side)) if text
    )


def quote_feature_label(name: str) -> str:
    for left, right in QUOTE_PAIRS:
        prefix = f"{left}_{right}_spread"
        if name.startswith(prefix):
            label = f"فاصلهٔ {QUOTE_LABELS_FA[left]} از {QUOTE_LABELS_FA[right]}"
            tail = name.removeprefix(prefix)
            if tail.startswith("_chg_"):
                minutes = tail.removeprefix("_chg_").removesuffix("m_bps")
                return f"تغییر {minutes} دقیقه‌ای {label} (bp)"
            return f"{label} (bp)"
    for prefix, label in QUOTE_LABELS_FA.items():
        if name.startswith(f"{prefix}_ret_"):
            minutes = name.removeprefix(f"{prefix}_ret_").removesuffix("m_bps")
            return f"بازده {minutes} دقیقه‌ای {label} (bp)"
    return {
        "herat_tomorrow_today_carry_bps": "فاصلهٔ هرات فردا از روز (bp)",
        "herat_reference_is_today": "انتخاب هرات روز برای مرجع",
        "union_to_parity_bps": "فاصلهٔ مظنهٔ اتحادیه از برابری (bp)",
        "herat_selected_age_s": "سن مظنهٔ هراتِ مرجع (ثانیه)",
        "herat_today_age_s": "سن مظنهٔ هرات روز (ثانیه)",
        "herat_tomorrow_age_s": "سن مظنهٔ هرات فردا (ثانیه)",
        "herat_unspecified_age_s": "سن مظنهٔ هرات با تسویهٔ نامشخص (ثانیه)",
        "xauusd_age_s": "سن مظنهٔ اونس (ثانیه)",
        "usdt_toman_age_s": "سن مظنهٔ تتر (ثانیه)",
        "paxg_age_s": "سن مظنهٔ پکس‌گلد (ثانیه)",
        "gold_union_age_s": "سن مظنهٔ اتحادیه (ثانیه)",
        "gold_aggregate_age_s": "سن مظنهٔ تجمیعی آب‌شده (ثانیه)",
        "coin_imam_toman_age_s": "سن مظنهٔ سکه (ثانیه)",
    }.get(name, name)


@dataclass(slots=True)
class MarketCandidates:
    columns: dict[str, np.ndarray] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    coverage: dict[str, object] = field(default_factory=dict)

    def add(self, name: str, label: str, values: np.ndarray) -> None:
        self.columns[name] = values.astype(np.float32, copy=False)
        self.labels[name] = label


def _trailing_sum(values: np.ndarray, bars: int) -> np.ndarray:
    cumulative = np.concatenate(([0.0], np.cumsum(values, dtype=float)))
    end = np.arange(1, cumulative.size)
    return cumulative[end] - cumulative[np.maximum(end - bars, 0)]


def _lag(values: np.ndarray, bars: int) -> np.ndarray:
    shifted = np.full(values.shape, np.nan)
    if bars < len(values):
        shifted[bars:] = values[:-bars]
    return shifted


def _ratio(numerator: np.ndarray, denominator: np.ndarray) -> np.ndarray:
    return np.divide(
        numerator, denominator, out=np.full(numerator.shape, np.nan), where=denominator > 0
    )


def _book_features(
    output: MarketCandidates, book: Book, entries: Sequence[tuple[int, ScrubbedOfferTick]],
    grid: np.ndarray, indices: np.ndarray, step: int, seed: BookSeed | None = None,
) -> np.ndarray:
    prefix = "__".join(book).lower()
    label = _book_label(book)
    buckets = np.fromiter((row[0] for row in entries), dtype=np.int64, count=len(entries))
    occurred = np.fromiter((row[1].occurred_epoch for row in entries), dtype=float, count=len(entries))
    known = np.fromiter((row[1].effective_known_epoch for row in entries), dtype=float, count=len(entries))
    prices = np.fromiter(
        (row[1].clean_price_toman or np.nan for row in entries), dtype=float, count=len(entries)
    )
    quantity = np.fromiter((row[1].quantity for row in entries), dtype=float, count=len(entries))
    price_ok = np.fromiter(
        (row[1].is_ml_spot_eligible for row in entries), dtype=bool, count=len(entries)
    ) & np.isfinite(prices) & (prices > 0)
    quantity = np.where(np.isfinite(quantity) & (quantity > 0), quantity, 0.0)
    total = np.bincount(buckets, minlength=grid.size)
    good_buckets = buckets[price_ok]
    good_count = np.bincount(good_buckets, minlength=grid.size)
    good_qty = np.bincount(good_buckets, weights=quantity[price_ok], minlength=grid.size)
    received_delay = np.bincount(buckets, weights=known - occurred, minlength=grid.size)
    grams = np.fromiter(
        (row[1].gram_weight_note or 0 for row in entries), dtype=float, count=len(entries)
    )
    gram_count = np.bincount(buckets, weights=grams > 0, minlength=grid.size)
    grams_sum = np.bincount(buckets, weights=grams, minlength=grid.size)

    # Carry the newest event time that was already known. A late older event
    # contributes to flow but cannot replace the current quote.  When a thin-book
    # seed exists it stands in for the out-of-window history: any in-window offer
    # older than the seed stays out of the mark race exactly as it would in a full
    # replay, where it could never outrank the newer seed event.
    order = np.lexsort((known[price_ok], occurred[price_ok]))
    offered = prices[price_ok][order]
    when = occurred[price_ok][order]
    ordered_bucket = good_buckets[order]
    seed_event = seed.event if seed is not None else None
    if seed_event is None:
        ranks = np.arange(order.size)
    else:
        ranks = np.flatnonzero(
            (occurred[price_ok][order] >= seed_event[0])
            & (known[price_ok][order] >= seed_event[1])
        )
    latest_rank = np.full(grid.size, -1, dtype=int)
    if ranks.size:
        np.maximum.at(latest_rank, ordered_bucket[ranks], ranks)
    latest_rank = np.maximum.accumulate(latest_rank)
    observed = latest_rank >= 0
    log_mark = np.full(grid.size, np.nan)
    age = np.full(grid.size, np.nan)
    if observed.any():
        picked = ranks[latest_rank[observed]]
        log_mark[observed] = BPS * np.log(offered[picked])
        age[observed] = grid[observed] - when[picked]
    if seed is not None:
        carried = latest_rank < 0
        log_mark[carried] = BPS * np.log(seed.clean_price_toman)
        age[carried] = grid[carried] - seed.occurred_epoch
    output.add(f"{prefix}__age_s", f"سن آخرین آفر {label} (ثانیه)", age[indices])

    for minutes in (5, 15, 60, 240):
        bars = max(1, minutes * 60 // step)
        n = _trailing_sum(total, bars)
        valid = _trailing_sum(good_count, bars)
        fields = (
            ("arrivals", "تعداد آفر", n),
            ("quantity", "حجم آفر معتبر", _trailing_sum(good_qty, bars)),
            ("mean_size", "میانگین حجم هر آفر معتبر", _ratio(_trailing_sum(good_qty, bars), valid)),
            ("excluded_share", "سهم آفر بدون قیمت قابل استفاده", _ratio(n - valid, n)),
            ("arrival_delay", "میانگین تأخیر دریافت (ثانیه)", _ratio(_trailing_sum(received_delay, bars), n)),
            ("mean_grams", "میانگین وزن ثبت‌شده", _ratio(_trailing_sum(grams_sum, bars), _trailing_sum(gram_count, bars))),
            ("ret_bps", "بازده آخرین قیمت (bp)", log_mark - _lag(log_mark, bars)),
        )
        for field_name, caption, values in fields:
            output.add(f"{prefix}__{field_name}_{minutes}m", f"{caption} {label} در {minutes} دقیقه", values[indices])

    # The decimal positions are enumerated mechanically for every book.
    for scale in (10_000, 100_000):
        digits = (offered.astype(np.int64) // scale) % 10
        ordered_bucket = good_buckets[order]
        denominator = _trailing_sum(good_count, max(1, 900 // step))
        for digit in range(10):
            count = np.bincount(ordered_bucket[digits == digit], minlength=grid.size)
            share = _ratio(_trailing_sum(count, max(1, 900 // step)), denominator)
            output.add(
                f"{prefix}__digit_{scale}_{digit}_15m",
                f"سهم رقم {digit} در مرتبهٔ {scale} تومانی آفر {label} در ۱۵ دقیقه",
                share[indices],
            )
    return log_mark


def _seed_book_map(book_seeds: Sequence[BookSeed]) -> dict[Book, BookSeed]:
    """Pick the newest seed per book, plus the newest side per form and term."""

    concrete: dict[Book, BookSeed] = {}
    for seed in book_seeds:
        if not (
            math.isfinite(seed.clean_price_toman)
            and seed.clean_price_toman > 0
            and math.isfinite(seed.occurred_epoch)
            and math.isfinite(seed.effective_known_epoch)
        ):
            continue
        current = concrete.get(seed.book)
        if current is None or seed.event > current.event:
            concrete[seed.book] = seed
    seeded = dict(concrete)
    aggregate: dict[tuple[str, str], BookSeed] = {}
    for seed in concrete.values():
        if seed.side == "ALL":
            continue
        key = (seed.trade_form, seed.settlement)
        current = aggregate.get(key)
        if current is None or seed.event > current.event:
            aggregate[key] = seed
    for (trade_form, settlement), seed in aggregate.items():
        book = (trade_form, settlement, "ALL")
        current = seeded.get(book)
        if current is None or seed.event > current.event:
            seeded[book] = seed
    return seeded


def build_market_candidates(
    origins: np.ndarray, offers: Sequence[ScrubbedOfferTick], step: int,
    *, book_seeds: Sequence[BookSeed] = (),
) -> MarketCandidates:
    """Build book, sequence and spread candidates with a common clock."""

    output = MarketCandidates()
    if not origins.size:
        return output
    start, stop = int(origins[0]) - 86_400, int(origins[-1])
    grid = np.arange(start, stop + step, step)
    indices = ((origins - start) // step).astype(int)
    book_rows: dict[Book, list[tuple[int, ScrubbedOfferTick]]] = defaultdict(list)
    sequence: list[tuple[float, int, Book]] = []
    for offer in offers:
        known = offer.effective_known_epoch
        end = max(bar_end_epoch(offer.occurred_epoch, step), math.ceil(known / step) * step)
        if not start <= end <= stop:
            continue
        bucket = (end - start) // step
        book = (offer.trade_form, offer.settlement, offer.side)
        book_rows[book].append((bucket, offer))
        if book[-1] != "ALL":
            book_rows[(*book[:2], "ALL")].append((bucket, offer))
        if offer.clean_price_toman is not None and offer.is_ml_spot_eligible:
            sequence.append((known, bucket, book))
    seeded = _seed_book_map(
        tuple(
            seed
            for seed in book_seeds
            if math.isfinite(seed.occurred_epoch)
            and math.isfinite(seed.effective_known_epoch)
            and seed.occurred_epoch <= start
            and seed.effective_known_epoch <= start
        )
    )
    # A seeded book with no in-window offer must still be emitted: its carried
    # mark is what a full-history replay would have shown for that book.
    all_books = sorted(set(book_rows) | set(seeded))
    marks = {
        book: _book_features(
            output, book, book_rows.get(book, ()), grid, indices, step,
            seed=seeded.get(book),
        )
        for book in all_books
    }
    for (left, first), (right, second) in combinations(marks.items(), 2):
        prefix = f"{'__'.join(left).lower()}__vs__{'__'.join(right).lower()}"
        caption = f"فاصلهٔ {_book_label(left)} از {_book_label(right)} (bp)"
        spread = first - second
        output.add(f"{prefix}__spread", caption, spread[indices])
        for minutes in (5, 15, 60):
            changes = spread - _lag(spread, max(1, minutes * 60 // step))
            output.add(f"{prefix}__spread_chg_{minutes}m", f"تغییر {minutes} دقیقه‌ای {caption}", changes[indices])

    sequence.sort(key=lambda row: row[0])
    pairs: dict[tuple[Book, Book], list[int]] = defaultdict(list)
    for (before, _, first), (after, bucket, second) in pairwise(sequence):
        if 0 < after - before <= 30:
            pairs[(first, second)].append(bucket)
    for (first, second), buckets in sorted(pairs.items()):
        count = np.bincount(buckets, minlength=grid.size)
        prefix = f"{'__'.join(first).lower()}__then__{'__'.join(second).lower()}"
        description = f"توالی {_book_label(first)} و سپس {_book_label(second)} در ۳۰ ثانیه"
        for minutes in (15, 60):
            rolling = _trailing_sum(count, max(1, minutes * 60 // step))
            output.add(f"{prefix}_{minutes}m", f"تعداد {description} در {minutes} دقیقه", rolling[indices])
    output.coverage = {
        "offers_used_in_clock": sum(len(rows) for book, rows in book_rows.items() if book[-1] != "ALL"),
        "eligible_sequence_records": len(sequence), "offer_books": len(marks),
        "ordered_book_pairs": len(pairs), "book_spreads": len(marks) * (len(marks) - 1) // 2,
    }
    return output


def add_quote_event_candidates(
    output: MarketCandidates, origins: np.ndarray, quotes: Sequence[ExternalQuoteTick], step: int,
) -> None:
    """Measure changes and receipt timing on the original sequence of quote rows."""

    if not origins.size:
        return
    labels = {
        "XAUUSD": "اونس", "PAXG": "پکس‌گلد", "USDT_TOMAN": "تتر",
        "HERAT_TODAY": "هرات روز", "HERAT_TOMORROW": "هرات فردا",
        "HERAT_UNSPECIFIED": "هرات با تسویهٔ نامشخص", "GOLD_UNION": "مظنهٔ اتحادیه",
        "GOLD_AGGREGATE": "مظنهٔ تجمیعی آب‌شده", "COIN_IMAM_TOMAN": "سکهٔ امامی",
    }
    start, stop = int(origins[0]) - 86_400, int(origins[-1])
    periods = (stop - start) // step + 1
    indices = ((origins - start) // step).astype(int)
    buckets: dict[str, list[ExternalQuoteTick]] = defaultdict(list)
    for quote in quotes:
        if quote.series not in labels:
            continue
        low, high = EXTERNAL_PRICE_BOUNDS[quote.series]
        if start - step < quote.effective_known_epoch <= stop and low <= quote.price <= high:
            buckets[quote.series].append(quote)
    for key, records in buckets.items():
        records.sort(key=lambda quote: (quote.effective_known_epoch, quote.occurred_epoch))
        n = len(records)
        occurred = np.fromiter((q.occurred_epoch for q in records), dtype=float, count=n)
        known = np.fromiter((q.effective_known_epoch for q in records), dtype=float, count=n)
        price = np.fromiter((q.price for q in records), dtype=float, count=n)
        slots = np.ceil((known - start) / step).astype(int)
        arrivals = np.bincount(slots, minlength=periods)
        delay = np.bincount(slots, weights=known - occurred, minlength=periods)
        newest = occurred >= np.maximum.accumulate(occurred)
        event_slots = slots[newest][1:]
        changes = BPS * np.diff(np.log(price[newest]))
        elapsed = np.diff(occurred[newest])
        quote_count = np.bincount(event_slots, minlength=periods)
        squared = np.bincount(event_slots, weights=np.square(changes), minlength=periods)
        active = np.bincount(event_slots, weights=changes != 0, minlength=periods)
        up = np.bincount(event_slots, weights=changes > 0, minlength=periods)
        closely_spaced = np.bincount(event_slots, weights=(elapsed <= 20), minlength=periods)
        for minutes in (5, 15, 60):
            bars = max(1, minutes * 60 // step)
            samples = _trailing_sum(quote_count, bars)
            n_arrivals = _trailing_sum(arrivals, bars)
            fields = (
                ("receipts", "تعداد مظنهٔ رسیده", n_arrivals),
                ("delay", "میانگین تأخیر مظنه (ثانیه)", _ratio(_trailing_sum(delay, bars), n_arrivals)),
                ("rms_change", "اندازهٔ تغییر رکوردبه‌رکورد (bp)", np.sqrt(
                    _ratio(_trailing_sum(squared, bars), samples)
                )),
                ("change_share", "سهم مظنهٔ دارای تغییر قیمت", _ratio(_trailing_sum(active, bars), samples)),
                ("up_share", "سهم تغییرهای افزایشی", _ratio(_trailing_sum(up, bars), _trailing_sum(active, bars))),
                ("burst_share", "سهم مظنه‌های با فاصلهٔ حداکثر ۲۰ ثانیه", _ratio(
                    _trailing_sum(closely_spaced, bars), samples
                )),
            )
            for name, caption, values in fields:
                output.add(f"{key.lower()}__quote_{name}_{minutes}m",
                           f"{caption} {labels[key]} در {minutes} دقیقه", values[indices])
    output.coverage["quote_records_within_clock_by_series"] = {key: len(rows) for key, rows in buckets.items()}
