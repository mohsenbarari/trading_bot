#!/usr/bin/env python3
"""Read-only interleaved real-data benchmark for conversational offer ingress & parser.

Samples >=1,000 real single-offer messages from BOTH GROUP_1 & GROUP_2 in
``capture-staging.sqlite3`` and randomly interleaves them with >=500 diverse
non-offer/noise messages (real group replies, chat sentences, questions, URLs,
phone/card numbers, bullion quotes, emojis, symbols, and single-token fragments).
"""

from __future__ import annotations

import random
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.coin_groups import (
    CoinGroupMessageInput,
    parse_coin_group_offers,
)
from core.services.conversational_offer_parser import classify_text_offer_ingress


STAGING_DB = "/srv/trading-bot/market-data/state/market-processor/market-processor/capture-staging.sqlite3"

SYNTHETIC_NOISE = [
    "سلام", "سلام وقت بخیر", "درود بر دوستان", "صبح بخیر", "خسته نباشید",
    "ممنون از شما", "تشکر", "یا علی", "چشم", "حتما", "باشه", "فعلا",
    "امروز بازار چطوره؟", "فروش دارید؟", "خرید دارید؟", "قیمت امام چنده؟",
    "نرخ ربع چند شده؟", "نقدی دارید؟", "فردایی بازه؟", "پس‌فردا معامله میشه؟",
    "تک حساب میشه؟", "شماره کارت بفرست", "شماره تماس 09123456789",
    "6037991234567890", "5022291012345678", "https://t.me/somechannel",
    "http://example.com/123", "@test_trader سلام", "برکت", "مع شد",
    "معامله شد", "۱۰ تا برکت", "خریدم", "فروختم", "برداشتم", "دادم",
    "قبوله", "اوکیه", "حله", "برای من", "مال من", "واسه من", "نشد",
    "لغو", "انصراف", "آبشده فردایی 110200000 خرید", "آبشده نقدی 108500000 فروش",
    "5 مثقال خریدم", "10 گرم طلا 25400000", "دلار هرات 114500 فروش",
    "درهم دبی 51600", "اونس جهانی 3564.11", "امام", "بهار", "ربع", "نیم",
    "خ", "ف", "خرید", "فروش", "۱۰ تا", "۵ عدد", "یکجا", "نقدی", "فردایی",
    ".", "..", "...", "0", "00", "000", "✅", "❌", "👍", "🙏", "🔥", "💰",
    "ساعت 14:30:00", "موجوده", "معتبر", "هستم", "تمدید", "بالا", "آپ",
    "پیام تستی است", "بله درسته", "خیر اشتباهه", "باید بررسی کنیم",
    "الان میام", "یک لحظه صبر کنید", "فیش ارسال شد", "تایید شد",
    "سلام خوبی چخبر", "قیمت‌ها خیلی نوسان داره", "بازار بسته است",
    "تعطیل رسمی هست", "پنجشنبه نیمه تعطیله", "جمعه بازار تعطیله",
    "مبارک باشه", "خیر باشه", "پرسود باشید", "انشالله",
]


def main() -> int:
    con = sqlite3.connect("file:" + quote(STAGING_DB) + "?mode=ro", uri=True, timeout=5.0)
    root_rows = con.execute(
        """
        SELECT group_number, message_id, event_time_utc, message_text
        FROM coin_group_staged_messages
        WHERE reply_to_message_id IS NULL
          AND message_text IS NOT NULL
          AND trim(message_text) != ''
        ORDER BY rowid DESC
        LIMIT 5000
        """
    ).fetchall()
    reply_rows = con.execute(
        """
        SELECT message_text
        FROM coin_group_staged_messages
        WHERE reply_to_message_id IS NOT NULL
          AND message_text IS NOT NULL
          AND trim(message_text) != ''
        ORDER BY rowid DESC
        LIMIT 1200
        """
    ).fetchall()
    con.close()

    real_offers: list[tuple[int, str]] = []
    for grp, mid, ts, txt in root_rows:
        msg = CoinGroupMessageInput(
            group_number=int(grp),
            source_event_id=int(mid),
            published_at_utc=str(ts),
            available_at_utc=str(ts),
            text=str(txt),
        )
        parsed = parse_coin_group_offers(msg, allow_single_account=True)
        if len(parsed) == 1 and "\n" not in str(txt).strip():
            # Exclude messages with URLs, @mentions, ? or explicit completion verbs
            if re.search(r"https?://|t\.me/|@|[؟?]|برکت|مع\s*شد|خریدم|فروختم", str(txt)):
                continue
            real_offers.append((int(grp), str(txt)))

    # Keep balanced sample of up to 1,200 real single-line offers
    real_offers = real_offers[:1200]

    # Build genuine non-offer replies (filter out any replies that are actually standalone offers)
    real_noise: list[str] = []
    for (rtxt,) in reply_rows:
        s = str(rtxt).strip()
        if not s or len(s) > 200:
            continue
        if len(s) <= 25 or any(k in s for k in ("برکت", "مع ", "نشد", "ممنون", "سلام", "اوکی", "حله", "قبول", "برای من", "بده", "؟", "?")):
            # Exclude genuine counter-offers that have explicit unit qty + 5-6d price + side
            if re.search(r"\d+\s*(?:تا|عدد).*\d{5,6}", s) and re.search(r"[خف]|خرید|فروش", s):
                continue
            real_noise.append(s)
        if len(real_noise) >= 450:
            break

    dataset: list[tuple[str, str, str]] = []
    for grp, txt in real_offers:
        dataset.append(("OFFER", f"GROUP_{grp}", txt))
    for txt in real_noise:
        dataset.append(("NOISE", "REAL_REPLY", txt))
    for txt in SYNTHETIC_NOISE:
        dataset.append(("NOISE", "SYNTHETIC", txt))

    rng = random.Random(20261231)
    rng.shuffle(dataset)

    tp = fn = fp = tn = 0
    fn_samples: list[tuple[str, str, str]] = []
    fp_samples: list[tuple[str, str, str]] = []
    by_group: dict[str, list[int]] = {"GROUP_1": [0, 0], "GROUP_2": [0, 0]}

    for label, src, txt in dataset:
        dec = classify_text_offer_ingress(txt)
        if label == "OFFER":
            if dec.is_candidate:
                tp += 1
                by_group[src][0] += 1
            else:
                fn += 1
                by_group[src][1] += 1
                if len(fn_samples) < 20:
                    fn_samples.append((src, dec.reason, txt))
        else:
            if dec.is_candidate:
                fp += 1
                if len(fp_samples) < 20:
                    fp_samples.append((src, dec.reason, txt))
            else:
                tn += 1

    total_offers = tp + fn
    total_noise = fp + tn
    recall = (tp / total_offers * 100.0) if total_offers else 0.0
    fp_rate = (fp / total_noise * 100.0) if total_noise else 0.0

    print(f"=== INTERLEAVED REAL-DATA INGRESS BENCHMARK (n={len(dataset)}, seed=20261231) ===")
    print(f"Real single-line offers: TP={tp} FN={fn} (Recall={recall:.2f}%)")
    for g, (gtp, gfn) in sorted(by_group.items()):
        tot = gtp + gfn
        print(f"  {g}: {gtp}/{tot} ({gtp/max(1,tot)*100:.2f}%)")
    print(f"Interleaved noise (real replies + synthetic): TN={tn} FP={fp} (FP_rate={fp_rate:.2f}%)")
    if fn_samples:
        print("\nMissed REAL offers (FN samples):")
        for src, reason, txt in fn_samples:
            print(f"  [{src}] reason={reason} | {txt!r}")
    if fp_samples:
        print("\nFalse-positive NOISE (FP samples):")
        for src, reason, txt in fp_samples:
            print(f"  [{src}] reason={reason} | {txt!r}")
    return 0 if (recall >= 97.0 and fp_rate <= 1.0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
