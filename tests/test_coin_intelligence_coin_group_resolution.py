"""Causal, same-book commodity validation tests for private coin groups."""

from __future__ import annotations

import unittest

from core.market_intelligence.coin_group_resolution import (
    CoinPriceAnchor,
    CoinPriceAnchorIndex,
    resolve_coin_group_offers,
    resolved_coin_group_observations,
)
from core.market_intelligence.coin_groups import CoinGroupMessageInput


def source(text: str, **changes: object) -> CoinGroupMessageInput:
    values: dict[str, object] = {
        "group_number": 1,
        "source_event_id": "private-message-7",
        "published_at_utc": "2026-08-04T10:10:00Z",
        "available_at_utc": "2026-08-04T10:10:05Z",
        "text": text,
    }
    values.update(changes)
    return CoinGroupMessageInput(**values)  # type: ignore[arg-type]


def anchor(code: str, price: int, at: str, **changes: object) -> CoinPriceAnchor:
    values: dict[str, object] = {
        "commodity_code": code,
        "price_project_thousand_toman": price,
        "event_time_utc": at,
        "available_at_utc": at,
        "settlement_term": "TOMORROW",
        "trade_form": "PHYSICAL",
    }
    values.update(changes)
    return CoinPriceAnchor(**values)  # type: ignore[arg-type]


class CoinGroupResolutionTests(unittest.TestCase):
    def test_indexed_anchors_match_iterable_causal_resolution(self) -> None:
        anchors = (
            anchor("IMAM", 186_800, "2026-08-04T10:08:00Z"),
            anchor(
                "IMAM",
                186_900,
                "2026-08-04T10:09:00Z",
                available_at_utc="2026-08-04T10:10:06Z",
            ),
            anchor("IMAM", 187_000, "2026-08-04T10:11:00Z"),
            anchor("IMAM", 186_700, "2026-08-04T07:00:00Z"),
            anchor(
                "IMAM",
                186_850,
                "2026-08-04T10:09:30Z",
                settlement_term="CASH",
            ),
        )
        supplemental = (
            anchor(
                "IMAM",
                186_900,
                "2026-08-04T10:09:00Z",
                evidence_kind="PROVISIONAL_EXPLICIT_CLUSTER",
            ),
        )
        message = source("امام فروش فردا 186,900 / 5 تا")

        iterable_result = resolve_coin_group_offers(
            message,
            anchors=anchors,
            supplemental_anchors=supplemental,
        )
        index = CoinPriceAnchorIndex(anchors)
        indexed_result = resolve_coin_group_offers(
            message,
            anchors=index,
            supplemental_anchors=supplemental,
        )

        assert indexed_result == iterable_result

        dynamic = anchor("IMAM", 187_050, "2026-08-04T10:10:30Z")
        index.add(dynamic)
        later_message = source(
            "امام فروش فردا 187,000 / 5 تا",
            published_at_utc="2026-08-04T10:11:00Z",
            available_at_utc="2026-08-04T10:11:05Z",
        )
        assert resolve_coin_group_offers(
            later_message,
            anchors=index,
        ) == resolve_coin_group_offers(
            later_message,
            anchors=(*anchors, dynamic),
        )

    def test_explicit_name_can_be_supported_by_same_book_prior_context(self) -> None:
        result = resolve_coin_group_offers(
            source("امام فروش فردا 186,900 / 5 تا"),
            anchors=(
                anchor("IMAM", 186_700, "2026-08-04T10:08:00Z"),
                anchor("IMAM", 186_800, "2026-08-04T10:09:00Z"),
                anchor("BAHAR", 181_700, "2026-08-04T10:08:30Z"),
                anchor("BAHAR", 181_800, "2026-08-04T10:09:30Z"),
            ),
        )[0]
        assert (result.commodity_code, result.quality_state) == ("IMAM", "ELIGIBLE")
        assert result.anchor_count == 2

    def test_named_typo_is_rejected_not_silently_relabelled(self) -> None:
        result = resolve_coin_group_offers(
            source("امام خرید فردا 181,900 / 5 تا"),
            anchors=(
                anchor("IMAM", 186_500, "2026-08-04T10:08:00Z"),
                anchor("IMAM", 186_700, "2026-08-04T10:09:00Z"),
                anchor("BAHAR", 181_700, "2026-08-04T10:08:30Z"),
                anchor("BAHAR", 181_800, "2026-08-04T10:09:30Z"),
            ),
        )[0]
        assert (result.commodity_code, result.quality_state) == ("IMAM", "REJECTED")
        assert "CONFLICTS" in result.resolution_reason

    def test_group_consensus_cannot_overrule_an_explicit_commodity(self) -> None:
        result = resolve_coin_group_offers(
            source("امام خرید فردا 181,900 / 5 تا"),
            anchors=(
                anchor(
                    "BAHAR",
                    181_700,
                    "2026-08-04T10:08:00Z",
                    evidence_kind="GROUP_DERIVED",
                ),
                anchor(
                    "BAHAR",
                    181_800,
                    "2026-08-04T10:09:00Z",
                    evidence_kind="GROUP_DERIVED",
                ),
            ),
        )[0]
        assert (result.commodity_code, result.quality_state) == (
            "IMAM",
            "ELIGIBLE",
        )
        assert "NONAUTHORITATIVE" in result.resolution_reason

    def test_unnamed_offer_can_be_resolved_only_by_decisive_prior_context(self) -> None:
        result = resolve_coin_group_offers(
            source("خرید 181,900 / 5 تا فردایی"),
            anchors=(
                anchor("BAHAR", 181_700, "2026-08-04T10:08:00Z"),
                anchor("BAHAR", 181_800, "2026-08-04T10:09:00Z"),
                anchor("IMAM", 186_500, "2026-08-04T10:08:30Z"),
                anchor("IMAM", 186_700, "2026-08-04T10:09:30Z"),
            ),
        )[0]
        assert (result.commodity_code, result.quality_state) == ("BAHAR", "ELIGIBLE")
        assert result.resolution_reason.startswith("UNNAMED")

    def test_compact_cash_offer_resolves_with_complete_prior_book_coverage(self) -> None:
        result = resolve_coin_group_offers(
            source("3تا نقدی 187خ"),
            anchors=(
                anchor(
                    "IMAM",
                    186_900,
                    "2026-08-04T10:08:00Z",
                    settlement_term="CASH",
                ),
                anchor(
                    "IMAM",
                    187_100,
                    "2026-08-04T10:09:00Z",
                    settlement_term="CASH",
                ),
                anchor(
                    "BAHAR",
                    181_900,
                    "2026-08-04T10:08:30Z",
                    settlement_term="CASH",
                ),
                anchor(
                    "BAHAR",
                    182_100,
                    "2026-08-04T10:09:30Z",
                    settlement_term="CASH",
                ),
            ),
        )[0]
        assert (
            result.commodity_code,
            result.price_project_thousand_toman,
            result.quantity,
            result.side,
            result.settlement_term,
            result.quality_state,
        ) == ("IMAM", 187_000, 3, "BUY", "CASH", "ELIGIBLE")

    def test_unnamed_full_coin_requires_coverage_for_both_overlapping_books(self) -> None:
        result = resolve_coin_group_offers(
            source("فروش 188,900 / 5 تا"),
            anchors=(
                anchor("BAHAR", 188_600, "2026-08-04T10:08:00Z"),
                anchor("BAHAR", 188_700, "2026-08-04T10:09:00Z"),
            ),
        )[0]
        assert result.commodity_code is None
        assert result.quality_state == "PENDING_REVIEW"
        assert "OVERLAPPING_COMMODITY" in result.resolution_reason

    def test_future_wrong_book_or_too_thin_anchor_cannot_validate(self) -> None:
        result = resolve_coin_group_offers(
            source("ربع بهار فروش 52,300 / 5 تا"),
            anchors=(
                anchor("QUARTER_BAHAR", 52_250, "2026-08-04T10:11:00Z"),
                anchor("QUARTER_BAHAR", 52_300, "2026-08-04T10:09:00Z", settlement_term="CASH"),
                anchor("QUARTER_BAHAR", 52_300, "2026-08-04T10:09:30Z"),
            ),
        )[0]
        assert result.quality_state == "ELIGIBLE"
        assert result.anchor_count == 0

    def test_stale_same_book_anchors_cannot_freeze_a_new_price_regime(self) -> None:
        result = resolve_coin_group_offers(
            source("امام فروش فردا 188,900 / 5 تا"),
            anchors=(
                anchor("IMAM", 184_500, "2026-08-04T07:00:00Z"),
                anchor("IMAM", 184_700, "2026-08-04T07:01:00Z"),
            ),
        )[0]
        assert result.quality_state == "ELIGIBLE"
        assert result.anchor_count == 0

    def test_recent_causal_anchors_override_an_older_intraday_regime(self) -> None:
        result = resolve_coin_group_offers(
            source("فروش 188,900 / 5 تا"),
            anchors=(
                anchor("IMAM", 180_000, "2026-08-04T08:20:00Z"),
                anchor("IMAM", 180_200, "2026-08-04T08:30:00Z"),
                anchor("IMAM", 180_400, "2026-08-04T08:40:00Z"),
                anchor("IMAM", 188_700, "2026-08-04T10:06:00Z"),
                anchor("IMAM", 188_800, "2026-08-04T10:08:00Z"),
                anchor("BAHAR", 184_000, "2026-08-04T10:06:30Z"),
                anchor("BAHAR", 184_100, "2026-08-04T10:08:30Z"),
            ),
        )[0]
        assert (result.commodity_code, result.quality_state) == ("IMAM", "ELIGIBLE")
        assert result.anchor_count == 2

    def test_resolved_fact_waits_until_reconciliation_is_available_and_has_no_private_fields(self) -> None:
        observations = resolved_coin_group_observations(
            source("بهار فروش فردا 181,900 / 5 تا"),
            anchors=(
                anchor("BAHAR", 181_700, "2026-08-04T10:08:00Z"),
                anchor("BAHAR", 181_800, "2026-08-04T10:09:00Z"),
            ),
            resolution_available_at_utc="2026-08-04T10:12:00Z",
        )
        observation = observations[0].normalized()
        assert (observation.quality_state, observation.available_at_utc) == ("ELIGIBLE", "2026-08-04T10:12:00Z")
        assert "private-message" not in observation.attributes_json
        assert "raw" not in observation.attributes_json

    def test_owner_midpoint_unnamed_offer_is_ignored_while_clear_price_is_eligible(self) -> None:
        anchors = (
            anchor("BAHAR", 242_350, "2026-08-04T10:08:00Z"),
            anchor("BAHAR", 242_400, "2026-08-04T10:09:00Z"),
            anchor("IMAM", 249_500, "2026-08-04T10:08:30Z"),
            anchor("IMAM", 249_600, "2026-08-04T10:09:30Z"),
        )
        # 245,500 is in the ambiguous 245-246 midpoint -> IGNORED per R01
        midpoint = resolve_coin_group_offers(source("۱۰ تا ۲۴۵۵۰۰ ف فردا"), anchors=anchors)[0]
        assert midpoint.quality_state == "IGNORED"
        assert "MIDPOINT_AMBIGUOUS" in midpoint.resolution_reason

        # 240,000 is clearly Bahar -> ELIGIBLE COIN_BAHAR
        clear_bahar = resolve_coin_group_offers(source("۱۰ تا ۲۴۰۰۰۰ ف فردا"), anchors=anchors)[0]
        assert (clear_bahar.commodity_code, clear_bahar.quality_state) == ("BAHAR", "ELIGIBLE")

    def test_day_after_tomorrow_per_commodity_fallback_ignores_under_quorum_single_anchor(self) -> None:
        # 1 explicit DAY_AFTER_TOMORROW IMAM anchor (< MINIMUM_ANCHOR_COUNT) must not mask TOMORROW MODEL_SNAPSHOT anchors
        anchors = (
            CoinPriceAnchor("IMAM", 253_800, "2026-08-04T10:05:00Z", "2026-08-04T10:05:05Z", "DAY_AFTER_TOMORROW", "PHYSICAL", evidence_kind="GROUP_DERIVED"),
            CoinPriceAnchor("IMAM", 251_700, "2026-08-04T10:07:00Z", "2026-08-04T10:07:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
            CoinPriceAnchor("IMAM", 251_900, "2026-08-04T10:08:00Z", "2026-08-04T10:08:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
            CoinPriceAnchor("BAHAR", 244_000, "2026-08-04T10:07:00Z", "2026-08-04T10:07:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
            CoinPriceAnchor("BAHAR", 244_100, "2026-08-04T10:08:00Z", "2026-08-04T10:08:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
        )
        msg = source("۱۰ تا ۲۵۳۵۰۰ خ پس فردا")
        index = CoinPriceAnchorIndex(anchors)
        refs = index.reference_prices(
            settlement_term="DAY_AFTER_TOMORROW",
            trade_form="PHYSICAL",
            source_event_time_utc=msg.published_at_utc,
            source_available_at_utc=msg.available_at_utc,
        )
        assert "IMAM" in refs and len(refs["IMAM"]) >= 2
        assert "BAHAR" in refs and len(refs["BAHAR"]) >= 2
        res_iter = resolve_coin_group_offers(msg, anchors=anchors)[0]
        res_idx = resolve_coin_group_offers(msg, anchors=index)[0]
        for res in (res_iter, res_idx):
            assert (res.commodity_code, res.settlement_term, res.quality_state) == (
                "IMAM",
                "DAY_AFTER_TOMORROW",
                "ELIGIBLE",
            )

    def test_day_after_tomorrow_uses_quorum_imam_center_plus_tomorrow_bahar_coverage(self) -> None:
        # 2 DAY_AFTER_TOMORROW IMAM anchors + 0 DAY_AFTER_TOMORROW BAHAR anchors should combine with TOMORROW BAHAR anchors
        anchors = (
            CoinPriceAnchor("IMAM", 253_400, "2026-08-04T10:05:00Z", "2026-08-04T10:05:05Z", "DAY_AFTER_TOMORROW", "PHYSICAL", evidence_kind="GROUP_DERIVED"),
            CoinPriceAnchor("IMAM", 253_600, "2026-08-04T10:06:00Z", "2026-08-04T10:06:05Z", "DAY_AFTER_TOMORROW", "PHYSICAL", evidence_kind="GROUP_DERIVED"),
            CoinPriceAnchor("IMAM", 251_700, "2026-08-04T10:07:00Z", "2026-08-04T10:07:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
            CoinPriceAnchor("IMAM", 251_900, "2026-08-04T10:08:00Z", "2026-08-04T10:08:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
            CoinPriceAnchor("BAHAR", 244_000, "2026-08-04T10:07:00Z", "2026-08-04T10:07:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
            CoinPriceAnchor("BAHAR", 244_100, "2026-08-04T10:08:00Z", "2026-08-04T10:08:05Z", "TOMORROW", "PHYSICAL", evidence_kind="MODEL_SNAPSHOT"),
        )
        msg = source("۱۰ تا ۲۵۳۵۰۰ خ پس فردا")
        index = CoinPriceAnchorIndex(anchors)
        for res in (
            resolve_coin_group_offers(msg, anchors=anchors)[0],
            resolve_coin_group_offers(msg, anchors=index)[0],
        ):
            assert (res.commodity_code, res.settlement_term, res.quality_state) == (
                "IMAM",
                "DAY_AFTER_TOMORROW",
                "ELIGIBLE",
            )
            assert res.relative_distance == 0.0
