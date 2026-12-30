"""Phase 1 tests verifying optional, fail-open, bit-for-bit identical coin_rate_engine bridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.coin_rate_engine import (
    build_coin_rate_estimates,
    load_estimator_news_context,
)
from core.market_intelligence.market_contracts import MarketObservation, derive_event_key
from core.market_intelligence.market_store import (
    connect_market_store,
    initialize_market_store,
    upsert_observation,
)


def _make_seeded_db(tmp_path: Path, as_of: datetime) -> sqlite3.Connection:
    con = connect_market_store(tmp_path / "coin_bridge.sqlite3")
    initialize_market_store(con)

    def add_obs(
        key: str,
        dt: datetime,
        *,
        source_code: str,
        instrument: str,
        price: int,
        price_unit: str,
        settlement: str,
        trade_form: str,
        event_type: str = "QUOTE",
        side: str = "MID",
    ) -> None:
        iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        ek = derive_event_key("v4-bridge-test", key)
        upsert_observation(
            con,
            MarketObservation(
                event_key=ek,
                source_code=source_code,
                source_family="MANUAL_REVIEW",
                event_time_utc=iso,
                available_at_utc=iso,
                instrument=instrument,
                market_label="TEST_RATE",
                settlement_term=settlement,
                trade_form=trade_form,
                event_type=event_type,
                side=side,
                price=Decimal(price),
                price_unit=price_unit,
                quantity=Decimal(5),
                quantity_unit="COUNT",
                is_conditional=False,
                attributes={},
            ),
        )
        con.execute(
            "UPDATE market_observations SET inserted_at_utc=? WHERE event_key=?",
            (iso, ek),
        )

    for mins in (20, 10, 5, 1):
        add_obs(
            f"mg_{mins}",
            as_of - timedelta(minutes=mins),
            source_code="PRIVATE_GOLD_CHANNEL",
            instrument="MELTED_GOLD_PRIVATE",
            price=100_000_000,
            price_unit="TOMAN_PER_MESGHAL_750",
            settlement="TOMORROW",
            trade_form="PAPER_NORMAL",
        )

    for i, (mins, side, px) in enumerate([
        (15, "BUY", 239_800),
        (12, "SELL", 240_200),
        (6, "BUY", 239_900),
        (2, "SELL", 240_100),
    ]):
        add_obs(
            f"c_{i}",
            as_of - timedelta(minutes=mins),
            source_code="GROUP_1",
            instrument="COIN_IMAM",
            price=px,
            price_unit="PROJECT_THOUSAND_TOMAN",
            settlement="TOMORROW",
            trade_form="PHYSICAL",
            event_type="OFFER",
            side=side,
        )
    con.commit()
    return con


def test_load_estimator_news_context_fail_open(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    assert load_estimator_news_context(tmp_path / "missing.json", as_of=now) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not-json", encoding="utf-8")
    assert load_estimator_news_context(bad, as_of=now) is None
    exp = tmp_path / "exp.json"
    exp.write_text(
        json.dumps({"as_of_epoch": int(now.timestamp()) - 7200, "expires_epoch": int(now.timestamp()) - 3600}),
        encoding="utf-8",
    )
    assert load_estimator_news_context(exp, as_of=now) is None
    no_ver = tmp_path / "no_ver.json"
    no_ver.write_text(
        json.dumps({"as_of_epoch": int(now.timestamp()) - 60, "expires_epoch": int(now.timestamp()) + 3000, "keshik_banks_active": True}),
        encoding="utf-8",
    )
    assert load_estimator_news_context(no_ver, as_of=now) is None
    good = tmp_path / "good.json"
    good.write_text(
        json.dumps({
            "schema_version": "v4_estimator_news_ctx_1",
            "as_of_epoch": int(now.timestamp()) - 60,
            "expires_epoch": int(now.timestamp()) + 3000,
            "keshik_banks_active": True,
        }),
        encoding="utf-8",
    )
    loaded = load_estimator_news_context(good, as_of=now)
    assert loaded is not None and loaded["keshik_banks_active"] is True


def test_coin_rate_engine_news_context_none_identical_and_shock_widens_band(tmp_path: Path) -> None:
    as_of = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    con = _make_seeded_db(tmp_path, as_of)
    try:
        base = build_coin_rate_estimates(con, as_of_utc=as_of, settlements=("TOMORROW",))
        with_none = build_coin_rate_estimates(con, as_of_utc=as_of, settlements=("TOMORROW",), news_context=None)
        assert base == with_none

        imam_base = next(r for r in base if r.commodity_code == "IMAM" and r.settlement_term == "TOMORROW")
        assert imam_base.status == "ESTIMATED"
        base_width = imam_base.upper_project_price - imam_base.lower_project_price

        shock_res = build_coin_rate_estimates(
            con,
            as_of_utc=as_of,
            settlements=("TOMORROW",),
            news_context={
                "schema_version": "v4_estimator_news_ctx_1",
                "as_of_epoch": int(as_of.timestamp()) - 60,
                "expires_epoch": int(as_of.timestamp()) + 3540,
                "l4_breaking_shock": True,
                "keshik_banks_active": True,
                "tehran_settlement_regime": "SETTLEMENT_SHIFTED",
                "cbi_coin_auction_flag": True,
            },
        )
        imam_shock = next(r for r in shock_res if r.commodity_code == "IMAM" and r.settlement_term == "TOMORROW")
        assert imam_shock.status == "ESTIMATED"
        shock_width = imam_shock.upper_project_price - imam_shock.lower_project_price
        assert shock_width > base_width
    finally:
        con.close()
