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
        assert imam_shock.news_ctx_applied is True
        assert "L4_BREAKING_SHOCK" in imam_shock.news_ctx_flags
        assert "SETTLEMENT_SHIFTED" in imam_shock.news_ctx_flags
        assert "KESHIK_BANKS_ACTIVE" in imam_shock.news_ctx_flags
        assert "CBI_COIN_AUCTION" in imam_shock.news_ctx_flags
        assert imam_base.news_ctx_applied is False
        assert imam_base.news_ctx_flags == ()
    finally:
        con.close()


def test_imam_bahar_non_overlap_and_auto_select_under_l4_shock(tmp_path: Path) -> None:
    from core.market_intelligence.market_snapshot import (
        build_market_snapshot,
        validate_market_snapshot,
    )
    from core.market_intelligence.storefront_estimator_feed import (
        build_storefront_estimator_feed,
    )
    try:
        from core.market_intelligence.coin_inference import infer_coin_commodity
    except ModuleNotFoundError:
        infer_coin_commodity = None

    as_of = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    con = connect_market_store(tmp_path / "overlap.sqlite3")
    initialize_market_store(con)
    try:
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
            ek = derive_event_key("v4-overlap-test", key)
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
                price=109_800_000,
                price_unit="TOMAN_PER_MESGHAL_750",
                settlement="TOMORROW",
                trade_form="PHYSICAL",
            )
        for i, (mins, side, px) in enumerate([
            (3, "BUY", 253_900),
            (2, "SELL", 254_100),
        ]):
            add_obs(
                f"imam_{i}",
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
        for i, (mins, side, px) in enumerate([
            (3, "BUY", 247_900),
            (2, "SELL", 248_100),
        ]):
            add_obs(
                f"bahar_{i}",
                as_of - timedelta(minutes=mins),
                source_code="GROUP_1",
                instrument="COIN_BAHAR",
                price=px,
                price_unit="PROJECT_THOUSAND_TOMAN",
                settlement="TOMORROW",
                trade_form="PHYSICAL",
                event_type="OFFER",
                side=side,
            )
        con.commit()

        base = {
            r.commodity_code: r
            for r in build_coin_rate_estimates(con, as_of_utc=as_of, settlements=("TOMORROW",))
        }
        assert base["IMAM"].lower_project_price > base["BAHAR"].upper_project_price
        base_imam_w = base["IMAM"].upper_project_price - base["IMAM"].lower_project_price
        base_bahar_w = base["BAHAR"].upper_project_price - base["BAHAR"].lower_project_price

        ctx_path = tmp_path / "ctx.json"
        ctx_path.write_text(
            json.dumps({
                "schema_version": "v4_estimator_news_ctx_1",
                "as_of_epoch": int(as_of.timestamp()) - 60,
                "expires_epoch": int(as_of.timestamp()) + 3540,
                "l4_breaking_shock": True,
                "shock_severity": 0.85,
                "active_macro_release": True,
                "keshik_banks_active": True,
                "tehran_settlement_regime": "SETTLEMENT_SHIFTED",
                "cbi_coin_auction_flag": True,
                "cbi_gold_bar_auction_flag": True,
                "market_confirm_status": "TAPE_CONFIRMED",
            }),
            encoding="utf-8",
        )
        snap = build_market_snapshot(
            con, as_of_utc=as_of, settlements=("CASH", "TOMORROW"), news_context_path=ctx_path
        )
        validate_market_snapshot(snap)
        assert snap["rates"]["news_ctx"]["applied"] is True
        assert "L4_BREAKING_SHOCK" in snap["rates"]["news_ctx"]["flags"]
        assert snap["rates"]["news_ctx"]["market_confirm_status"] == "TAPE_CONFIRMED"

        shock_map = {
            item["commodity_code"]: item
            for item in snap["rates"]["items"]
            if item["settlement_term"] == "TOMORROW"
        }
        imam_s = shock_map["IMAM"]
        bahar_s = shock_map["BAHAR"]
        # Strict non-overlap AND outer shock widening
        assert imam_s["lower_project_price"] > bahar_s["upper_project_price"]
        assert (imam_s["upper_project_price"] - imam_s["lower_project_price"]) > base_imam_w
        assert (bahar_s["upper_project_price"] - bahar_s["lower_project_price"]) > base_bahar_w

        # coin_inference stays AUTO_SELECT (not degraded to CONFIRM) at each coin center
        if infer_coin_commodity is not None:
            inf_imam = infer_coin_commodity(
                snap,
                price_project_thousand_toman=imam_s["estimated_project_price"],
                settlement_term="TOMORROW",
                now_utc=as_of,
            )
            inf_bahar = infer_coin_commodity(
                snap,
                price_project_thousand_toman=bahar_s["estimated_project_price"],
                settlement_term="TOMORROW",
                now_utc=as_of,
            )
            assert inf_imam.status == "AUTO_SELECT"
            assert inf_bahar.status == "AUTO_SELECT"
        else:
            # ml-venv lacks pydantic; verify the exact AUTO_SELECT preconditions directly
            for target_code, target_item in (("IMAM", imam_s), ("BAHAR", bahar_s)):
                px = target_item["estimated_project_price"]
                hits = [
                    it["commodity_code"]
                    for it in shock_map.values()
                    if it["status"] == "ESTIMATED"
                    and it["lower_project_price"] <= px <= it["upper_project_price"]
                ]
                assert hits == [target_code], f"expected unique {target_code}, got {hits}"
                assert target_item["confidence"] in {"HIGH", "MEDIUM"}

        # Opt-in off snapshot reports applied=False, flags=[]
        snap_off = build_market_snapshot(con, as_of_utc=as_of, settlements=("CASH", "TOMORROW"))
        validate_market_snapshot(snap_off)
        assert snap_off["rates"]["news_ctx"]["applied"] is False
        assert snap_off["rates"]["news_ctx"]["flags"] == []

        # Storefront feed propagates observability opt-in
        feed_on = build_storefront_estimator_feed(con, as_of_utc=as_of, news_context_path=ctx_path)
        sf_imam_on = next(
            it for it in feed_on["items"]
            if it["commodity_code"] == "IMAM" and it["settlement_term"] == "TOMORROW"
        )
        assert sf_imam_on["estimator"]["news_ctx_applied"] is True
        assert "L4_BREAKING_SHOCK" in sf_imam_on["estimator"]["news_ctx_flags"]

        feed_off = build_storefront_estimator_feed(con, as_of_utc=as_of)
        sf_imam_off = next(
            it for it in feed_off["items"]
            if it["commodity_code"] == "IMAM" and it["settlement_term"] == "TOMORROW"
        )
        assert sf_imam_off["estimator"]["news_ctx_applied"] is False
        assert sf_imam_off["estimator"]["news_ctx_flags"] == []
    finally:
        con.close()


def test_keshik_and_settlement_shifted_stale_anchor_and_half_life(tmp_path: Path) -> None:
    as_of = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    con = connect_market_store(tmp_path / "keshik_shift.sqlite3")
    initialize_market_store(con)
    try:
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
            ek = derive_event_key("v4-keshik-test", key)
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

        for mins in (90, 60, 10, 2):
            add_obs(
                f"mg_{mins}",
                as_of - timedelta(minutes=mins),
                source_code="PRIVATE_GOLD_CHANNEL",
                instrument="MELTED_GOLD_PRIVATE",
                price=100_000_000,
                price_unit="TOMAN_PER_MESGHAL_750",
                settlement="TOMORROW",
                trade_form="PHYSICAL",
            )
        # Stale anchor (75 min old) with high premium so low-date decay difference is visible
        add_obs(
            "bahar_stale",
            as_of - timedelta(minutes=75),
            source_code="GROUP_1",
            instrument="COIN_BAHAR",
            price=228_300,
            price_unit="PROJECT_THOUSAND_TOMAN",
            settlement="TOMORROW",
            trade_form="PHYSICAL",
            event_type="OFFER",
            side="BUY",
        )
        con.commit()

        base = next(
            r for r in build_coin_rate_estimates(con, as_of_utc=as_of, settlements=("TOMORROW",))
            if r.commodity_code == "BAHAR"
        )
        shifted = next(
            r for r in build_coin_rate_estimates(
                con,
                as_of_utc=as_of,
                settlements=("TOMORROW",),
                news_context={
                    "schema_version": "v4_estimator_news_ctx_1",
                    "as_of_epoch": int(as_of.timestamp()) - 60,
                    "expires_epoch": int(as_of.timestamp()) + 3540,
                    "keshik_banks_active": True,
                    "tehran_settlement_regime": "SETTLEMENT_SHIFTED",
                },
            )
            if r.commodity_code == "BAHAR"
        )
        # Residual decays faster toward intrinsic AND width widens
        intrinsic = int(round(100_000.0 * 2.253 / 50.0) * 50)
        assert abs(shifted.estimated_project_price - intrinsic) <= abs(base.estimated_project_price - intrinsic)
        assert (shifted.upper_project_price - shifted.lower_project_price) > (base.upper_project_price - base.lower_project_price)
        assert shifted.news_ctx_applied is True
        assert "SETTLEMENT_SHIFTED" in shifted.news_ctx_flags
        assert "KESHIK_BANKS_ACTIVE" in shifted.news_ctx_flags
        # Invalid/expired context fails open with applied=False
        expired = next(
            r for r in build_coin_rate_estimates(
                con,
                as_of_utc=as_of,
                settlements=("TOMORROW",),
                news_context={
                    "schema_version": "v4_estimator_news_ctx_1",
                    "as_of_epoch": int(as_of.timestamp()) - 7200,
                    "expires_epoch": int(as_of.timestamp()) - 3600,
                    "tehran_settlement_regime": "SETTLEMENT_SHIFTED",
                },
            )
            if r.commodity_code == "BAHAR"
        )
        assert expired.news_ctx_applied is False
        assert expired.news_ctx_flags == ()
        assert expired == base
    finally:
        con.close()


def test_write_estimator_context_snapshot_chmod_0644_under_restrictive_umask(tmp_path: Path) -> None:
    import os
    import stat

    from core.market_intelligence.v4_brain.desk_news import (
        build_estimator_context_snapshot,
        write_estimator_context_snapshot,
    )

    out_path = tmp_path / "estimator_context_snapshot.json"
    snap = build_estimator_context_snapshot(
        as_of_epoch=1_798_628_000,
        l4_breaking_shock=True,
        shock_severity=0.85,
        market_confirm_status="TAPE_CONFIRMED",
    )
    old_umask = os.umask(0o077)
    try:
        written = write_estimator_context_snapshot(snap, output_path=out_path)
    finally:
        os.umask(old_umask)
    assert written == out_path
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o644


def test_publisher_relay_parser_and_runtime_propagate_news_context(tmp_path: Path) -> None:
    from core.market_intelligence.estimator_snapshot_runtime import (
        publish_estimator_snapshot,
        publish_extended_estimator_rates_sidecar,
    )
    from core.market_intelligence.snapshot_publisher import publish_rate_ready_snapshot
    from scripts.relay_production_coin_inference_snapshot import (
        build_parser as build_relay_parser,
    )

    parser = build_relay_parser()
    parsed_default = parser.parse_args([
        "publish-relay",
        "--environment", "production",
        "--production-confirmation", "publish-production-coin-inference-snapshot",
        "--source-root", "/srv/production-source",
        "--market-store", "/srv/production-source/market.sqlite3",
        "--runtime-root", "/srv/production-runtime",
        "--snapshot", "/srv/production-runtime/coin-rates.json",
    ])
    assert parsed_default.news_context_path is None
    parsed_with_ctx = parser.parse_args([
        "publish-relay",
        "--environment", "production",
        "--production-confirmation", "publish-production-coin-inference-snapshot",
        "--source-root", "/srv/production-source",
        "--market-store", "/srv/production-source/market.sqlite3",
        "--runtime-root", "/srv/production-runtime",
        "--snapshot", "/srv/production-runtime/coin-rates.json",
        "--news-context-path", str(tmp_path / "ctx.json"),
    ])
    assert parsed_with_ctx.news_context_path == str(tmp_path / "ctx.json")

    as_of = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
    con = _make_seeded_db(tmp_path, as_of)
    try:
        from core.market_intelligence.market_fact_adapter import initialize_adapter_store

        initialize_adapter_store(con)
        # Ensure metadata singleton exists for publish_estimator_snapshot
        con.execute(
            "INSERT OR IGNORE INTO market_store_metadata(singleton, schema_version) VALUES(1, 1)"
        )
        # Add DAY_AFTER_TOMORROW melted + coin rows so extended sidecar estimates too
        iso = (as_of - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for key, source_code, instrument, price, unit, form, event_type, side in (
            ("dat_mg", "PRIVATE_GOLD_CHANNEL", "MELTED_GOLD_PRIVATE", 100_500_000, "TOMAN_PER_MESGHAL_750", "PHYSICAL", "QUOTE", "MID"),
            ("dat_imam", "GROUP_1", "COIN_IMAM", 240_500, "PROJECT_THOUSAND_TOMAN", "PHYSICAL", "OFFER", "SELL"),
        ):
            ek = derive_event_key("v4-bridge-dat", key)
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
                    settlement_term="DAY_AFTER_TOMORROW",
                    trade_form=form,
                    event_type=event_type,
                    side=side,
                    price=Decimal(price),
                    price_unit=unit,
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
        for seq, (ek, ev_iso, av_iso) in enumerate(
            con.execute(
                "SELECT event_key, event_time_utc, available_at_utc FROM market_observations"
            ).fetchall(),
            start=1,
        ):
            fid = f"{seq:064x}"
            con.execute(
                """
                INSERT INTO private_fact_adapter_projections(
                    fact_id, stream_id, source_sequence, fact_revision, event_key,
                    payload_hash, quality_state, envelope_hash, status,
                    occurred_at_utc, available_at_utc, parsed_at_utc,
                    transferred_at_utc, adapted_at_utc, updated_at_utc
                ) VALUES(?, 'test-stream', ?, 1, ?, ?, 'ELIGIBLE', ?, 'APPLIED', ?, ?, ?, ?, ?, ?)
                """,
                (fid, seq, ek, f"{seq:064x}", f"{seq:064x}", ev_iso, av_iso, av_iso, av_iso, av_iso, av_iso),
            )
        con.commit()
    finally:
        con.close()

    store_path = tmp_path / "coin_bridge.sqlite3"
    ctx_path = tmp_path / "ctx.json"
    ctx_path.write_text(
        json.dumps({
            "schema_version": "v4_estimator_news_ctx_1",
            "as_of_epoch": int(as_of.timestamp()) - 60,
            "expires_epoch": int(as_of.timestamp()) + 3540,
            "l4_breaking_shock": True,
            "shock_severity": 0.85,
            "market_confirm_status": "TAPE_CONFIRMED",
        }),
        encoding="utf-8",
    )

    # 1. publish_rate_ready_snapshot: default None -> applied=False, explicit path -> applied=True
    snap_off_path = tmp_path / "snap_off.json"
    res_off = publish_rate_ready_snapshot(
        market_store_path=store_path,
        snapshot_path=snap_off_path,
        as_of_utc=as_of,
    )
    assert res_off.status == "PUBLISHED"
    doc_off = json.loads(snap_off_path.read_text(encoding="utf-8"))
    assert doc_off["rates"]["news_ctx"]["applied"] is False
    assert doc_off["rates"]["news_ctx"]["flags"] == []

    snap_on_path = tmp_path / "snap_on.json"
    res_on = publish_rate_ready_snapshot(
        market_store_path=store_path,
        snapshot_path=snap_on_path,
        as_of_utc=as_of,
        news_context_path=ctx_path,
    )
    assert res_on.status == "PUBLISHED"
    doc_on = json.loads(snap_on_path.read_text(encoding="utf-8"))
    assert doc_on["rates"]["news_ctx"]["applied"] is True
    assert "L4_BREAKING_SHOCK" in doc_on["rates"]["news_ctx"]["flags"]

    # 2. publish_estimator_snapshot: wider IMAM TOMORROW bounds when news_context_path is passed
    est_off_out = tmp_path / "est_off.json"
    publish_estimator_snapshot(
        market_store_path=store_path,
        state_path=tmp_path / "state_off.sqlite3",
        output_path=est_off_out,
        feed_mode="PRIVATE_PRIMARY",
        as_of_utc=as_of,
    )
    est_on_out = tmp_path / "est_on.json"
    publish_estimator_snapshot(
        market_store_path=store_path,
        state_path=tmp_path / "state_on.sqlite3",
        output_path=est_on_out,
        feed_mode="PRIVATE_PRIMARY",
        as_of_utc=as_of,
        news_context_path=ctx_path,
    )
    est_off_doc = json.loads(est_off_out.read_text(encoding="utf-8"))
    est_on_doc = json.loads(est_on_out.read_text(encoding="utf-8"))
    imam_off = next(r for r in est_off_doc["rates"] if r["instrument"] == "COIN_IMAM" and r["settlement"] == "TOMORROW")
    imam_on = next(r for r in est_on_doc["rates"] if r["instrument"] == "COIN_IMAM" and r["settlement"] == "TOMORROW")
    w_off = int(imam_off["upper_bound"]) - int(imam_off["lower_bound"])
    w_on = int(imam_on["upper_bound"]) - int(imam_on["lower_bound"])
    assert w_on > w_off

    # 3. publish_extended_estimator_rates_sidecar propagates news_ctx_applied + flags, and fails open if missing
    ext_on_out = tmp_path / "ext_on.json"
    ext_on = publish_extended_estimator_rates_sidecar(
        market_store_path=store_path,
        output_path=ext_on_out,
        as_of_utc=as_of,
        snapshot_version=1,
        feed_mode="PRIVATE_PRIMARY",
        news_context_path=ctx_path,
    )
    assert ext_on["rates"]
    assert all(r["news_ctx_applied"] is True and "L4_BREAKING_SHOCK" in r["news_ctx_flags"] for r in ext_on["rates"])

    ext_missing = publish_extended_estimator_rates_sidecar(
        market_store_path=store_path,
        output_path=tmp_path / "ext_missing.json",
        as_of_utc=as_of,
        snapshot_version=2,
        feed_mode="PRIVATE_PRIMARY",
        news_context_path=tmp_path / "does_not_exist.json",
    )
    assert ext_missing["rates"]
    assert all(r["news_ctx_applied"] is False and r["news_ctx_flags"] == [] for r in ext_missing["rates"])
