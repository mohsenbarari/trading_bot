"""Phase 2 causality, shrinkage, burst-suppression, and Twelve Data UPSERT tests."""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import sqlite3
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.clock_calendar import tehran_day_epoch
from core.market_intelligence.v4_brain.offer_engine import (
    DynamicPatternScorer6D,
    PATTERN_COUNT,
    PATTERN_INDEX,
    PH_DAT,
    PH_TOM,
    PN_TOM,
    SIDE_BUY,
    SIDE_SELL,
    aggregate_events_to_grid,
    scan_abshodeh_offers_chronological,
)
from core.market_intelligence.v4_brain.xau_external_feeds import (
    TwelveDataXAUClient,
    backfill_xau_from_twelvedata,
)


def test_offer_engine_zero_lookahead_causality() -> None:
    base = tehran_day_epoch(date(2026, 12, 28), 11, 0, 0)
    ep1 = np.array([base + i * 2 for i in range(25)], dtype=np.int64)
    sub1 = np.array([PN_TOM if i % 4 else PH_TOM for i in range(25)], dtype=np.int8)
    side1 = np.array([SIDE_BUY if i % 2 == 0 else SIDE_SELL for i in range(25)], dtype=np.int8)
    px1 = np.array([100_000_000.0 + i * 25_000.0 for i in range(25)], dtype=np.float64)

    t_cut = int(ep1[12])
    # Mutate future aggressively
    px2 = px1.copy()
    side2 = side1.copy()
    px2[13:] = 150_000_000.0
    side2[13:] = SIDE_BUY

    ev_ep1, ev_p1 = scan_abshodeh_offers_chronological(ep1, sub1, side1, px1)
    ev_ep2, ev_p2 = scan_abshodeh_offers_chronological(ep2_in := ep1.copy(), sub1, side2, px2)
    m1 = ev_ep1 <= t_cut
    m2 = ev_ep2 <= t_cut
    assert np.array_equal(ev_ep1[m1], ev_ep2[m2])
    assert np.array_equal(ev_p1[m1], ev_p2[m2])


def test_offer_engine_warmup_and_intraday_reopen_burst_suppression() -> None:
    # 09:01 Tehran morning warmup must suppress OFFER_BURST_BUY
    t_warm = tehran_day_epoch(date(2026, 12, 28), 9, 1, 0)
    ep_w = np.array([t_warm + i for i in range(8)], dtype=np.int64)
    sub_w = np.full(8, PN_TOM, dtype=np.int8)
    side_w = np.full(8, SIDE_BUY, dtype=np.int8)
    px_w = np.full(8, 100_000_000.0, dtype=np.float64)
    _eep, epid = scan_abshodeh_offers_chronological(ep_w, sub_w, side_w, px_w)
    assert PATTERN_INDEX["OFFER_BURST_BUY"] not in set(epid.tolist())

    # Normal 11:00 after a 200s gap must suppress OFFER_BURST_BUY inside 30s reopen window
    t_norm = tehran_day_epoch(date(2026, 12, 28), 11, 0, 0)
    ep_g = np.array([t_norm - 250] + [t_norm + i for i in range(8)], dtype=np.int64)
    sub_g = np.full(9, PN_TOM, dtype=np.int8)
    side_g = np.full(9, SIDE_BUY, dtype=np.int8)
    px_g = np.full(9, 100_000_000.0, dtype=np.float64)
    _eep2, epid2 = scan_abshodeh_offers_chronological(ep_g, sub_g, side_g, px_g)
    assert PATTERN_INDEX["OFFER_BURST_BUY"] not in set(epid2.tolist())

    # PH_DAT < PH_TOM inversion must trigger
    ep_d = np.array([t_norm + 600, t_norm + 605], dtype=np.int64)
    sub_d = np.array([PH_TOM, PH_DAT], dtype=np.int8)
    side_d = np.array([SIDE_BUY, SIDE_SELL], dtype=np.int8)
    px_d = np.array([101_000_000.0, 100_500_000.0], dtype=np.float64)
    _eep3, epid3 = scan_abshodeh_offers_chronological(ep_d, sub_d, side_d, px_d)
    assert PATTERN_INDEX["INVERSION_PH_DAT_LT_PH_TOM"] in set(epid3.tolist())


def test_dynamic_6d_scorer_shrinkage_safe() -> None:
    rng = np.random.default_rng(7)
    n = 120
    xc = np.zeros((n, PATTERN_COUNT), dtype=np.float32)
    xc[:10, 0] = 2.0  # sparse pattern
    y = rng.normal(0.0, 20.0, size=n)
    y[:10] = 500.0  # extreme target on sparse cell
    ctx = {
        "regime": np.array(["TREND_UP" if i % 2 == 0 else "COMPRESSION" for i in range(n)], dtype=object),
        "long_ctx": np.array(["L_UP"] * n, dtype=object),
        "med_ctx": np.array(["M_FLAT"] * n, dtype=object),
        "short_ctx": np.array(["S_UP"] * n, dtype=object),
        "jalali_weekday": np.array([i % 7 for i in range(n)], dtype=np.int8),
        "tehran_session": np.array(["S1_MORNING"] * n, dtype=object),
    }
    scorer = DynamicPatternScorer6D(prior_k=40.0, top_pairs=5, min_pair_support=5)
    scorer.fit(xc, y, ctx)
    # Sparse 10-obs cell shrunk by 10/(10+40)=0.20 -> must be far smaller than 500!
    assert abs(scorer.pattern_lift[0]) < 150.0
    scores = scorer.transform_scores(xc, ctx)
    assert scores.shape == (n, 8)
    assert np.all(np.isfinite(scores))


def test_twelvedata_backfill_upsert_preserves_history(tmp_path: Path) -> None:
    dbp = tmp_path / "xau_inst.sqlite3"
    responses = [
        {"status": "ok", "values": [{"datetime": "2026-10-01 10:00:00", "open": "3500", "high": "3510", "low": "3495", "close": "3505", "volume": "0"}]},
        {"status": "ok", "values": [
            {"datetime": "2026-12-21 10:00:00", "open": "3600", "high": "3610", "low": "3595", "close": "3605", "volume": "0"},
            # Sunday closed-market synthetic OTC bar must be filtered out!
            {"datetime": "2026-12-20 10:00:00", "open": "3590", "high": "3591", "low": "3589", "close": "3590", "volume": "0"},
        ]},
    ]
    idx = 0

    def fake_fetch(_url: str) -> tuple[int, bytes]:
        nonlocal idx
        payload = responses[idx]
        idx += 1
        return 200, json.dumps(payload).encode("utf-8")

    client = TwelveDataXAUClient(api_key="DUMMY", fetch_fn=fake_fetch, budget_db_path=dbp)
    r1 = backfill_xau_from_twelvedata(intervals=("1h",), db_path=dbp, client=client)
    r2 = backfill_xau_from_twelvedata(intervals=("1h",), db_path=dbp, client=client)
    assert r1["1h"]["ok"] and r2["1h"]["ok"]
    assert r2["1h"]["total_stored"] == 2
