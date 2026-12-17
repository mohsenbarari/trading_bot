"""Conservative reply-chain trade linking for short-lived coin-group staging.

Only a structurally linked and explicit confirmation creates a trade fact.
Requests, blessings without an attributable offerer confirmation, ambiguous
reply parents, and quantity overfills remain out of the model-facing store.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import re
from typing import Iterable, Mapping

from .coin_group_resolution import ResolvedCoinGroupOffer
from .coin_group_staging import StagedCoinGroupMessage
from .coin_groups import (
    _PRICE_BOUNDS,
    _explicit_quantity,
    _price_candidates,
    _text as _normalize_group_text,
    coin_group_settlement_markers,
    resolve_coin_group_settlement,
)
from .coin_offer_conditions import (
    condition_exclusion_spans,
    is_takht_single_account,
    score_offer_condition_severity,
)
from .market_contracts import MarketObservation, derive_event_key, normalize_utc


COIN_GROUP_TRADE_LINKER_VERSION = "coin-group-trade-link-v8-owner-calibrated"
MAX_REPLY_DEPTH = 12
MAX_REPLY_AGE_SECONDS = 2 * 60 * 60
MAX_NEGOTIATED_PRICE_RELATIVE_DELTA = 0.05
_NUMBER = re.compile(
    r"(?<!\d)(\d[٬،,./]\d{2}[٬،,./]\d{3}|"
    r"\d{1,3}(?:[٬،,./]\d{3})+|\d{2,3}[٬،,./]\d{1,2}|"
    r"\d{2,3}[٬،,./]\d{4,5}|\d{2,9})(?!\d)"
)
_SMALL_NUMBER = re.compile(r"(?<!\d)(\d{1,3})(?!\d)")
_CANCEL = re.compile(
    r"کنسل|لغو|منتفی|پاس|حذف|نشد|ندارم|اشتباه|عذر|بی\s*خیال|شرمنده|"
    r"خیر\s*ندار[ه]?|ضرر(?:ه|یه)|بالا\s*خریدم|پایین\s*فروختم|"
    r"قبول\s*نیست|نمی\s*(?:خوام|خواهم)|(?<![آ-ی])نه(?![آ-ی])|^\s*ن\s*[.،,:؛]*\s*$"
)
_PV_KHAS = re.compile(r"(?<![آ-ی])(?:خص|خصوصی|پی\s*وی)(?![آ-ی])")
_EXPLICIT_TRADE = re.compile(
    r"معامله|مع\s+با|مع\s+شد|انجام\s*شد|قطعی\s*شد|جوش\s*خورد|"
    r"خریدم|فروختم|برداشتم|مال\s+من|خرید(?:ه)?\s*شد|"
    r"فروخته\s*شد|فروش\s*(?:انجام\s*)?شد|دادن\s*بهم|(?<![آ-ی])مع(?![آ-ی])"
)
_SELF_CLOSE = re.compile(r"(?<![آ-ی])تمام(?![آ-ی])")
_CUMULATIVE = re.compile(r"کلا|کلن|جمعا|مجموعا|مجموع")
_ACCEPT = re.compile(
    r"برکت|خدا\s*برکت|الله\s*برکت|الله\s*ب(?=\s|[.،,:؛]|$)|مبارک|مال\s*شما|نوشتم|"
    r"^چشم\s+ب(?:\s|$)|"
    r"(?<![آ-ی])(?:بله|اوکی(?:ه)?|ت[اأ]یید|قبول(?:ه)?|"
    r"موافق(?:م)?|حله|شد|بزن(?:ید)?|بده|بردار|باش(?:ه)?|تمام|ب)(?![آ-ی])"
)
_BUY_MARKER = re.compile(
    r"(?<![آ-ی])(?:ب|خ)(?![آ-ی])|خریدم|برداشتم|مال\s+من"
)
_SELL_MARKER = re.compile(r"(?<![آ-ی])ف(?![آ-ی])|فروختم")
_PARTICIPATION_MARKER = re.compile(
    rf"(?:{_BUY_MARKER.pattern})|(?:{_SELL_MARKER.pattern})"
)


@dataclass(frozen=True, slots=True)
class CoinGroupOfferRecord:
    """Transient link between one resolved candidate and its staged root."""

    group_number: int
    message_id: int
    offerer_digest: bytes | None
    offer_event_time_utc: str
    offer_available_at_utc: str
    offer: ResolvedCoinGroupOffer


@dataclass(frozen=True, slots=True)
class LinkedCoinGroupTrade:
    """Private IDs exist only in memory; final projection keeps an opaque key."""

    group_number: int
    root_offer_message_id: int
    confirmation_message_id: int
    commodity_code: str | None
    price_project_thousand_toman: int
    quantity: int
    side: str
    settlement_term: str
    trade_form: str
    event_time_utc: str
    available_at_utc: str
    is_conditional: bool
    quality_state: str
    confirmation_kind: str
    is_aggregate: bool
    quantity_was_negotiated: bool
    resolution_reason: str
    condition_severity_score: int = 0


@dataclass(frozen=True, slots=True)
class _TradeCandidate:
    trade: LinkedCoinGroupTrade
    branch_ids: frozenset[int]
    participant_digests: frozenset[bytes]


def _text(value: str) -> str:
    return _normalize_group_text(value)


def _signal(text: str) -> str:
    normalized = _text(text)
    if not normalized or _CANCEL.search(normalized):
        return "REJECT"
    if "؟" in normalized or "?" in normalized:
        return "QUESTION"
    if _EXPLICIT_TRADE.search(normalized):
        return "EXPLICIT_TRADE"
    if _SELF_CLOSE.search(normalized) and not re.search(r"برکت|ب\b", normalized):
        return "SELF_CLOSE"
    if _ACCEPT.search(normalized):
        return "ACCEPT"
    if _PV_KHAS.search(normalized):
        return "PV_NEGOTIATION"
    if _BUY_MARKER.search(normalized):
        return "BUY_REQUEST"
    if _SELL_MARKER.search(normalized):
        return "SELL_REQUEST"
    return "NEGOTIATION"


def _quantity_and_spans(
    text: str,
    *,
    offer_price: int,
    extra_excluded_spans: Iterable[tuple[int, int]] = (),
) -> tuple[int | None, list[tuple[int, int]]]:
    excluded = tuple(extra_excluded_spans)
    explicit, spans = _explicit_quantity(text, excluded)
    if explicit is not None:
        return explicit, spans
    # Negotiation replies commonly omit «تا» (``ب ۱۰``, ``۹ب``, or a bare
    # ``۲۵``).  Accept one small integer only when the rest of the message is
    # an acceptance/question/quantity-shaped phrase; a three-digit price tail
    # such as ``۳۰۰`` must not become quantity.
    candidates = [
        item
        for item in _SMALL_NUMBER.finditer(text)
        if not _overlap(item.span(1), excluded)
        and 1 <= int(re.sub(r"\D", "", item.group(1))) <= 100
    ]
    other_price_shaped_number = bool(
        len(candidates) == 1
        and any(
            not _overlap(match.span(1), [*excluded, candidates[0].span(1)])
            and len(re.sub(r"\D", "", match.group(1))) >= 3
            for match in _NUMBER.finditer(text)
        )
    )
    if len(candidates) == 1 and (
        _PARTICIPATION_MARKER.search(text)
        or _ACCEPT.search(text)
        or _EXPLICIT_TRADE.search(text)
        or _SELF_CLOSE.search(text)
        or "؟" in text
        or "?" in text
        or re.fullmatch(r"\s*\d{1,3}\s*", text)
        or other_price_shaped_number
    ):
        candidate = candidates[0]
        value = int(re.sub(r"\D", "", candidate.group(1)))
        digits = len(re.sub(r"\D", "", candidate.group(1)))
        # In coin bargaining, bare three-digit multiples and two-digit values
        # near the root quote are price/tail shorthands.
        price_shorthand = bool(
            digits == 3
            or digits == 2
            and abs(value * 1000 - offer_price) / offer_price
            <= MAX_NEGOTIATED_PRICE_RELATIVE_DELTA
        )
        if not price_shorthand:
            return value, [candidate.span(1)]
    return None, []


def _overlap(span: tuple[int, int], spans: Iterable[tuple[int, int]]) -> bool:
    return any(span[0] < end and span[1] > start for start, end in spans)


def _rollover_3digit_price(offer_price: int, offer_side: str, tail: int) -> int:
    """Apply Owner Rule R12 side-aware 3-digit shorthand rollover."""

    base = (offer_price // 1000) * 1000
    candidate = base + tail
    side = str(offer_side or "").upper()
    if side == "SELL":
        return candidate if candidate <= offer_price else base - 1000 + tail
    if side == "BUY":
        return candidate if candidate >= offer_price else base + 1000 + tail
    return min((base - 1000 + tail, candidate, base + 1000 + tail), key=lambda v: (abs(v - offer_price), v))


def _negotiated_price_result(
    text: str,
    *,
    offer_price: int,
    quantity_spans: Iterable[tuple[int, int]],
    commodity_code: str | None,
    offer_side: str = "SELL",
) -> tuple[int | None, bool, bool]:
    """Return price, whether a price-like number existed, and safety status."""

    excluded = tuple(quantity_spans)
    numeric_seen = False
    candidates = {
        value
        for value, _score, _span in _price_candidates(
            text,
            excluded,
            commodity=commodity_code,
        )
    }
    for match in _NUMBER.finditer(text):
        if _overlap(match.span(1), excluded):
            continue
        numeric_seen = True
        digits = re.sub(r"\D", "", match.group(1))
        raw = int(digits)
        values: list[int] = []
        if len(digits) == 3 and (raw % 50 == 0 or raw % 10 == 0):
            values.append(_rollover_3digit_price(offer_price, offer_side, raw))
        elif len(digits) == 4 and raw % 50 == 0:
            base = (offer_price // 10_000) * 10_000
            values.extend((base - 10_000 + raw, base + raw, base + 10_000 + raw))
        elif len(digits) == 5 and offer_price >= 150_000:
            # Rule R18 / short 5-digit reply (`48300` under `248500`, `54200` under `254500`)
            restored = (offer_price // 100_000) * 100_000 + raw
            if abs(restored - offer_price) / offer_price <= MAX_NEGOTIATED_PRICE_RELATIVE_DELTA:
                values.append(restored)
        candidates.update(value for value in values if value > 0)
    low, high = _PRICE_BOUNDS.get(commodity_code or "", (20_000, 350_000))
    plausible = sorted(
        {value for value in candidates if low <= value <= high},
        key=lambda item: (abs(item - offer_price), item),
    )
    if not plausible:
        return None, numeric_seen, not numeric_seen
    winner = plausible[0]
    if (
        len(plausible) > 1
        and abs(plausible[0] - offer_price) == abs(plausible[1] - offer_price)
    ):
        return None, True, False
    safe = abs(winner - offer_price) / offer_price <= MAX_NEGOTIATED_PRICE_RELATIVE_DELTA
    return winner, True, safe


def _negotiated_price(
    text: str,
    *,
    offer_price: int,
    quantity_spans: Iterable[tuple[int, int]],
    commodity_code: str | None = None,
    offer_side: str = "SELL",
) -> int | None:
    winner, _seen, _safe = _negotiated_price_result(
        text,
        offer_price=offer_price,
        quantity_spans=quantity_spans,
        commodity_code=commodity_code,
        offer_side=offer_side,
    )
    return winner


def _message_map(messages: Iterable[StagedCoinGroupMessage]) -> dict[tuple[int, int], StagedCoinGroupMessage]:
    values: dict[tuple[int, int], StagedCoinGroupMessage] = {}
    for message in messages:
        key = (message.group_number, message.message_id)
        current = values.get(key)
        if current is None or message.revision > current.revision:
            values[key] = message
    return values


def _root_offer(
    message: StagedCoinGroupMessage,
    *,
    messages: Mapping[tuple[int, int], StagedCoinGroupMessage],
    offers: Mapping[tuple[int, int], CoinGroupOfferRecord],
) -> CoinGroupOfferRecord | None:
    current = message
    seen: set[int] = set()
    oldest_candidate: CoinGroupOfferRecord | None = None
    for _ in range(MAX_REPLY_DEPTH):
        key = (current.group_number, current.message_id)
        candidate = offers.get(key)
        if candidate is not None:
            # Negotiation replies can themselves look offer-shaped.  Keep
            # walking to the oldest offer candidate on this exact ancestry so
            # a counter-offer cannot steal the root from the original offer.
            oldest_candidate = candidate
        parent_id = current.reply_to_message_id
        if parent_id is None or parent_id in seen:
            return oldest_candidate if parent_id is None else None
        seen.add(parent_id)
        parent = messages.get((current.group_number, parent_id))
        if parent is None:
            # A retained counter-offer must not become a new root merely
            # because an older parent fell outside staging retention.
            return None
        current = parent
    return None


def _branch_from_root(
    message: StagedCoinGroupMessage,
    *,
    root: CoinGroupOfferRecord,
    messages: Mapping[tuple[int, int], StagedCoinGroupMessage],
) -> list[StagedCoinGroupMessage]:
    """Return exactly one reply path, excluding sibling/user branches."""

    reverse_path: list[StagedCoinGroupMessage] = []
    current = message
    seen: set[int] = set()
    for _ in range(MAX_REPLY_DEPTH):
        if current.message_id in seen:
            return []
        seen.add(current.message_id)
        reverse_path.append(current)
        if current.message_id == root.message_id:
            return list(reversed(reverse_path))
        parent_id = current.reply_to_message_id
        if parent_id is None:
            return []
        parent = messages.get((current.group_number, parent_id))
        if parent is None:
            return []
        current = parent
    return []


def _age_seconds(later: str, earlier: str) -> float:
    from datetime import datetime

    return (datetime.fromisoformat(later.replace("Z", "+00:00")) - datetime.fromisoformat(earlier.replace("Z", "+00:00"))).total_seconds()


def _append_gate_reason(current: str, gate: str) -> str:
    if current == "STRUCTURALLY_LINKED_CONFIRMED_TRADE":
        return gate
    if gate in current.split(";"):
        return current
    return current + ";" + gate


def _trade_from_confirmation(
    message: StagedCoinGroupMessage,
    *,
    root: CoinGroupOfferRecord,
    messages: Mapping[tuple[int, int], StagedCoinGroupMessage],
) -> tuple[LinkedCoinGroupTrade, frozenset[bytes]] | None:
    offer = root.offer
    if offer.quality_state == "IGNORED":
        return None
    if root.offerer_digest is None or message.sender_digest is None:
        return None
    if not 0 <= _age_seconds(message.event_time_utc, root.offer_event_time_utc) <= MAX_REPLY_AGE_SECONDS:
        return None
    signal = _signal(message.text)
    if signal in {"REJECT", "QUESTION", "NEGOTIATION", "PV_NEGOTIATION"}:
        return None
    branch = _branch_from_root(message, root=root, messages=messages)
    if len(branch) < 2:
        return None
    parent = branch[-2]
    owner_confirmation = message.sender_digest == root.offerer_digest
    direct_to_root = parent.message_id == root.message_id
    counterparty_digest: bytes | None = None
    participants: set[bytes] = set()
    pure_self_chain = all(
        item.sender_digest == root.offerer_digest for item in branch[1:]
    )

    if owner_confirmation and pure_self_chain:
        # Owner Rule R04: Offerer closing in PV via «مع» or «تمام» on own offer.
        # Keep cumulative «کلاً X تا خریدم» on the explicit aggregate trade kind.
        if signal not in {"EXPLICIT_TRADE", "SELF_CLOSE"}:
            return None
        participants = {root.offerer_digest}
        kind = (
            "OWNER_EXPLICIT_AGGREGATE_REPLY_TRADE"
            if direct_to_root and _CUMULATIVE.search(_text(message.text))
            else "OWNER_PV_SELF_CLOSE_TRADE"
        )
    elif owner_confirmation:
        if direct_to_root and signal != "EXPLICIT_TRADE":
            return None
        if not direct_to_root and signal not in {"ACCEPT", "EXPLICIT_TRADE", "SELF_CLOSE"}:
            return None
        for branch_message in reversed(branch[1:-1]):
            if (
                branch_message.sender_digest is not None
                and branch_message.sender_digest != root.offerer_digest
            ):
                counterparty_digest = branch_message.sender_digest
                break
        if not direct_to_root and counterparty_digest is None:
            return None
        participants = {root.offerer_digest}
        if counterparty_digest is not None:
            participants.add(counterparty_digest)
        kind = (
            "OWNER_EXPLICIT_AGGREGATE_REPLY_TRADE"
            if direct_to_root
            else "RECIPROCAL_OFFERER_CONFIRMATION"
        )
    elif (
        not direct_to_root
        and parent.sender_digest is not None
        and parent.sender_digest not in {root.offerer_digest, message.sender_digest}
        and signal in {"ACCEPT", "EXPLICIT_TRADE", "SELF_CLOSE"}
    ):
        # Owner Rule R05: two non-offerer participants confirming an independent trade
        # under an existing thread (`S1↔S2` or `S2↔S3`).
        sender_a = message.sender_digest
        sender_b = parent.sender_digest
        parent_sig = _signal(parent.text)
        parent_norm = _text(parent.text)
        p_cond_spans = condition_exclusion_spans(parent_norm)
        p_qty, p_qspans = _quantity_and_spans(
            parent_norm,
            offer_price=offer.price_project_thousand_toman,
            extra_excluded_spans=p_cond_spans,
        )
        p_price, p_pseen, _ = _negotiated_price_result(
            parent_norm,
            offer_price=offer.price_project_thousand_toman,
            quantity_spans=(*p_qspans, *p_cond_spans),
            commodity_code=offer.commodity_code,
            offer_side=offer.side,
        )
        if not (
            parent_sig in {"ACCEPT", "EXPLICIT_TRADE", "BUY_REQUEST", "SELL_REQUEST", "SELF_CLOSE"}
            or p_qty is not None
            or p_pseen
        ):
            return None
        participants = {sender_a, sender_b}
        kind = "THIRD_PARTY_RECIPROCAL_CONFIRMATION"
    else:
        counterparty_digest = message.sender_digest
        prior_counterparty_turn = any(
            item.sender_digest == counterparty_digest for item in branch[1:-1]
        )
        if direct_to_root:
            if signal != "EXPLICIT_TRADE":
                return None
        elif not (
            signal in {"ACCEPT", "EXPLICIT_TRADE", "SELF_CLOSE"}
            and parent.sender_digest == root.offerer_digest
            and prior_counterparty_turn
        ):
            return None
        participants = {root.offerer_digest, counterparty_digest}
        kind = (
            "COUNTERPARTY_EXPLICIT_REPLY_TRADE"
            if signal == "EXPLICIT_TRADE"
            else "RECIPROCAL_COUNTERPARTY_CONFIRMATION"
        )

    evidence = [
        item for item in branch[1:] if item.sender_digest in participants
    ]
    if any(is_takht_single_account(item.text) for item in evidence):
        return None
    last_reject_index = max(
        (index for index, item in enumerate(evidence) if _signal(item.text) == "REJECT"),
        default=-1,
    )
    active_evidence = evidence[last_reject_index + 1 :]
    quantity: int | None = None
    price: int | None = None
    price_is_safe = True
    price_is_ambiguous = False
    settlement = offer.settlement_term
    settlement_changed = False
    post_reject_has_terms = False
    max_severity = offer.condition_severity_score
    for evidence_message in active_evidence:
        normalized = _text(evidence_message.text)
        cond_spans = condition_exclusion_spans(normalized)
        candidate_quantity, spans = _quantity_and_spans(
            normalized,
            offer_price=offer.price_project_thousand_toman,
            extra_excluded_spans=cond_spans,
        )
        if candidate_quantity is not None:
            quantity = candidate_quantity
            post_reject_has_terms = True
        candidate_price, price_seen, candidate_price_is_safe = _negotiated_price_result(
            normalized,
            offer_price=offer.price_project_thousand_toman,
            quantity_spans=(*spans, *cond_spans),
            commodity_code=offer.commodity_code,
            offer_side=offer.side,
        )
        if price_seen:
            post_reject_has_terms = True
            price = candidate_price
            price_is_ambiguous = candidate_price is None
            price_is_safe = candidate_price_is_safe
        _c_flag, msg_sev, _c_tags = score_offer_condition_severity(
            normalized,
            event_time_utc=evidence_message.event_time_utc,
            settlement_term=settlement,
            trade_form=offer.trade_form,
        )
        if msg_sev > max_severity:
            max_severity = msg_sev
        explicit_cash, explicit_tomorrow = coin_group_settlement_markers(normalized)
        has_explicit_calendar = bool(
            re.search(r"پس\s*فردا|پسفردا|پنج\s*شنبه|پنجشنبه|شنبه|یک\s*شنبه|یکشنبه|دو\s*شنبه|دوشنبه|سه\s*شنبه|امروز", normalized)
        )
        if explicit_cash and explicit_tomorrow:
            return None
        if explicit_cash or explicit_tomorrow or has_explicit_calendar:
            post_reject_has_terms = True
            candidate_settlement = resolve_coin_group_settlement(
                normalized,
                published_at_utc=evidence_message.event_time_utc,
            )
            settlement_changed = candidate_settlement != offer.settlement_term
            settlement = candidate_settlement
    if last_reject_index >= 0 and not post_reject_has_terms:
        return None
    if price_is_ambiguous:
        return None
    quantity_was_negotiated = quantity is not None
    if quantity is None:
        if kind == "OWNER_EXPLICIT_AGGREGATE_REPLY_TRADE":
            return None
        quantity = offer.quantity
    if price is None:
        price = offer.price_project_thousand_toman
    is_aggregate = kind == "OWNER_EXPLICIT_AGGREGATE_REPLY_TRADE" and bool(
        _CUMULATIVE.search(_text(message.text))
    )
    if kind == "OWNER_PV_SELF_CLOSE_TRADE" and _CUMULATIVE.search(_text(message.text)):
        is_aggregate = True
    if offer.quality_state == "REJECTED":
        quality = "REJECTED"
        resolution_reason = "ROOT_OFFER_REJECTED:" + offer.resolution_reason
    elif offer.quality_state != "ELIGIBLE" or offer.commodity_code is None:
        quality = "PENDING_REVIEW"
        resolution_reason = "ROOT_OFFER_NOT_MODEL_ELIGIBLE:" + offer.resolution_reason
    elif is_aggregate and quantity > offer.quantity:
        quality = "PENDING_REVIEW"
        resolution_reason = "AGGREGATE_QUANTITY_EXCEEDS_ROOT_OFFER"
    else:
        quality = "ELIGIBLE"
        resolution_reason = "STRUCTURALLY_LINKED_CONFIRMED_TRADE"
    gates: list[str] = []
    if kind == "COUNTERPARTY_EXPLICIT_REPLY_TRADE":
        gates.append("COUNTERPARTY_DECLARATION_REQUIRES_OFFERER_CONFIRMATION")
    if not price_is_safe:
        gates.append("NEGOTIATED_PRICE_OUTSIDE_SAFE_RELATIVE_DELTA")
    if settlement_changed and settlement in {"CASH", "TOMORROW"}:
        gates.append("NEGOTIATED_SETTLEMENT_REQUIRES_SAME_BOOK_VALIDATION")
    if quality != "REJECTED" and gates:
        quality = "PENDING_REVIEW"
        for gate in gates:
            resolution_reason = _append_gate_reason(resolution_reason, gate)
    return LinkedCoinGroupTrade(
        group_number=root.group_number,
        root_offer_message_id=root.message_id,
        confirmation_message_id=message.message_id,
        commodity_code=offer.commodity_code,
        price_project_thousand_toman=price,
        quantity=quantity,
        side=offer.side,
        settlement_term=settlement,
        trade_form=offer.trade_form,
        event_time_utc=message.event_time_utc,
        available_at_utc=message.available_at_utc,
        is_conditional=offer.is_conditional or max_severity > 0,
        quality_state=quality,
        confirmation_kind=kind,
        is_aggregate=is_aggregate,
        quantity_was_negotiated=quantity_was_negotiated,
        resolution_reason=resolution_reason,
        condition_severity_score=max_severity,
    ), frozenset(participants)


def _is_excess_quantity_inquiry(text: str, *, confirmed_qty: int) -> bool:
    """Return True if message asks to add/increase beyond the already-confirmed trade."""

    normalized = _text(text)
    if not normalized:
        return False
    if re.search(r"بازم|دیگه|همچنان", normalized) and ("؟" in normalized or "?" in normalized):
        return True
    if re.search(r"بشه|میشه", normalized):
        qty, _ = _quantity_and_spans(normalized, offer_price=200_000)
        if qty is not None and qty > confirmed_qty:
            return True
    return False


def _has_later_participant_rejection(
    candidate: _TradeCandidate,
    *,
    children: Mapping[tuple[int, int], tuple[StagedCoinGroupMessage, ...]],
) -> bool:
    """Owner Rule R10: reject/cancel checks stay strictly inside participant branch."""

    trade = candidate.trade
    pending = list(children.get((trade.group_number, trade.confirmation_message_id), ()))
    seen: set[int] = set()
    while pending:
        message = pending.pop()
        if message.message_id in seen:
            continue
        seen.add(message.message_id)
        if message.sender_digest not in candidate.participant_digests:
            # Stop immediately on 3rd-party messages so S0 rejecting S2/S3
            # NEVER invalidates an already confirmed S0<->S1 trade!
            continue
        if _is_excess_quantity_inquiry(message.text, confirmed_qty=trade.quantity):
            # A participant refusing an extra bump (`۱۶ تا بشه؟` -> `ندارم`)
            # does NOT cancel the already-confirmed quantity.
            continue
        age = _age_seconds(message.event_time_utc, trade.event_time_utc)
        if age < 0 or age > MAX_REPLY_AGE_SECONDS:
            continue
        if _signal(message.text) == "REJECT":
            return True
        pending.extend(children.get((message.group_number, message.message_id), ()))
    return False


def _trade_from_sibling_confirmation(
    message: StagedCoinGroupMessage,
    *,
    root: CoinGroupOfferRecord,
    messages: Mapping[tuple[int, int], StagedCoinGroupMessage],
    children: Mapping[tuple[int, int], tuple[StagedCoinGroupMessage, ...]],
) -> tuple[LinkedCoinGroupTrade, frozenset[bytes]] | None:
    """Pair one unambiguous direct proposal with an owner's direct acceptance.

    Telegram users sometimes reply independently to the root instead of to
    each other.  This is accepted only when exactly one earlier counterparty
    sibling contains participation or negotiated terms.  Multiple users or
    multiple candidate branches remain unlinked.
    """

    if (
        root.offerer_digest is None
        or message.sender_digest != root.offerer_digest
        or message.reply_to_message_id != root.message_id
        or _signal(message.text) not in {"ACCEPT", "EXPLICIT_TRADE"}
        or _CUMULATIVE.search(_text(message.text))
    ):
        return None
    candidates: list[StagedCoinGroupMessage] = []
    for sibling in children.get((root.group_number, root.message_id), ()):
        if (
            sibling.message_id == message.message_id
            or sibling.sender_digest is None
            or sibling.sender_digest == root.offerer_digest
            or sibling.event_time_utc >= message.event_time_utc
            or not 0
            <= _age_seconds(message.event_time_utc, sibling.event_time_utc)
            <= 5 * 60
        ):
            continue
        signal = _signal(sibling.text)
        normalized = _text(sibling.text)
        quantity, spans = _quantity_and_spans(
            normalized,
            offer_price=root.offer.price_project_thousand_toman,
        )
        price, price_seen, _safe = _negotiated_price_result(
            normalized,
            offer_price=root.offer.price_project_thousand_toman,
            quantity_spans=spans,
            commodity_code=root.offer.commodity_code,
            offer_side=root.offer.side,
        )
        if signal in {
            "ACCEPT",
            "EXPLICIT_TRADE",
            "BUY_REQUEST",
            "SELL_REQUEST",
        } or quantity is not None or price is not None or price_seen:
            candidates.append(sibling)
    if len(candidates) != 1:
        return None
    proposal = candidates[0]
    synthetic_confirmation = replace(
        message,
        reply_to_message_id=proposal.message_id,
    )
    synthetic_messages = dict(messages)
    synthetic_messages[
        (message.group_number, message.message_id)
    ] = synthetic_confirmation
    linked = _trade_from_confirmation(
        synthetic_confirmation,
        root=root,
        messages=synthetic_messages,
    )
    if linked is None:
        return None
    trade, participants = linked
    return replace(
        trade,
        confirmation_kind="SIBLING_RECIPROCAL_OFFERER_CONFIRMATION",
    ), participants


def link_coin_group_trades(
    messages: Iterable[StagedCoinGroupMessage],
    offers: Iterable[CoinGroupOfferRecord],
) -> list[LinkedCoinGroupTrade]:
    """Link only confirmation chains; repeated fills cannot overrun an offer."""

    message_by_key = _message_map(messages)
    offer_by_key = {
        (offer.group_number, offer.message_id): offer
        for offer in offers
    }
    children: dict[tuple[int, int], list[StagedCoinGroupMessage]] = {}
    for message in message_by_key.values():
        if message.reply_to_message_id is not None:
            children.setdefault(
                (message.group_number, message.reply_to_message_id), []
            ).append(message)
    frozen_children = {key: tuple(value) for key, value in children.items()}
    candidates: list[_TradeCandidate] = []
    for message in sorted(message_by_key.values(), key=lambda item: (item.event_time_utc, item.message_id)):
        if message.reply_to_message_id is None:
            continue
        root = _root_offer(message, messages=message_by_key, offers=offer_by_key)
        if root is None or message.message_id == root.message_id:
            continue
        linked = _trade_from_sibling_confirmation(
            message,
            root=root,
            messages=message_by_key,
            children=frozen_children,
        ) or _trade_from_confirmation(message, root=root, messages=message_by_key)
        if linked is None:
            continue
        trade, participants = linked
        branch_ids = frozenset(
            item.message_id
            for item in _branch_from_root(message, root=root, messages=message_by_key)
        )
        candidates.append(_TradeCandidate(trade, branch_ids, participants))

    # One conversational branch can contain both a counterparty declaration
    # and the owner's later confirmation.  They are two pieces of evidence for
    # one fill, not two fills.  Prefer owner evidence, then the later terminal
    # confirmation; sibling reply branches remain independent.
    authority = {
        "OWNER_EXPLICIT_AGGREGATE_REPLY_TRADE": 3,
        "RECIPROCAL_OFFERER_CONFIRMATION": 3,
        "SIBLING_RECIPROCAL_OFFERER_CONFIRMATION": 3,
        "THIRD_PARTY_RECIPROCAL_CONFIRMATION": 3,
        "COUNTERPARTY_EXPLICIT_REPLY_TRADE": 2,
        "RECIPROCAL_COUNTERPARTY_CONFIRMATION": 2,
        "OWNER_PV_SELF_CLOSE_TRADE": 1,
    }
    selected: list[_TradeCandidate] = []
    for candidate in candidates:
        superseded = False
        for other in candidates:
            if other is candidate:
                continue
            same_root = (
                other.trade.group_number == candidate.trade.group_number
                and other.trade.root_offer_message_id == candidate.trade.root_offer_message_id
            )
            same_reply_path = (
                candidate.trade.confirmation_message_id in other.branch_ids
                or other.trade.confirmation_message_id in candidate.branch_ids
            )
            if not same_root or not same_reply_path:
                continue
            candidate_rank = (
                authority.get(candidate.trade.confirmation_kind, 0),
                candidate.trade.event_time_utc,
                candidate.trade.confirmation_message_id,
            )
            other_rank = (
                authority.get(other.trade.confirmation_kind, 0),
                other.trade.event_time_utc,
                other.trade.confirmation_message_id,
            )
            if other_rank > candidate_rank:
                superseded = True
                break
        if not superseded:
            selected.append(candidate)

    filled: dict[tuple[int, int], int] = {}
    trades: list[LinkedCoinGroupTrade] = []
    # Process confirmed reciprocal counterparty trades BEFORE PV self-close (`OWNER_PV_SELF_CLOSE_TRADE`)
    # and BEFORE unconfirmed counterparty-only claims (`COUNTERPARTY_EXPLICIT_REPLY_TRADE`).
    def _fill_order(item: _TradeCandidate) -> tuple[int, str, int]:
        kind = item.trade.confirmation_kind
        tier = (
            2 if kind == "COUNTERPARTY_EXPLICIT_REPLY_TRADE"
            else 1 if kind == "OWNER_PV_SELF_CLOSE_TRADE"
            else 0
        )
        return (tier, item.trade.event_time_utc, item.trade.confirmation_message_id)

    ordered_selected = sorted(selected, key=_fill_order)
    for candidate in ordered_selected:
        trade = candidate.trade
        if _has_later_participant_rejection(
            candidate,
            children=frozen_children,
        ):
            trade = replace(
                trade,
                quality_state=(
                    "REJECTED" if trade.quality_state == "REJECTED" else "PENDING_REVIEW"
                ),
                resolution_reason=_append_gate_reason(
                    trade.resolution_reason,
                    "PARTICIPANT_REJECTION_AFTER_CONFIRMATION",
                ),
            )
        if trade.confirmation_kind == "THIRD_PARTY_RECIPROCAL_CONFIRMATION":
            trades.append(trade)
            continue
        root_key = (trade.group_number, trade.root_offer_message_id)
        root = offer_by_key[root_key]
        if trade.confirmation_kind == "OWNER_PV_SELF_CLOSE_TRADE":
            already_filled = filled.get(root_key, 0)
            remaining = root.offer.quantity - already_filled
            if remaining <= 0:
                continue
            if not trade.quantity_was_negotiated and trade.quantity > remaining:
                trade = replace(trade, quantity=remaining)
            elif trade.quantity > remaining:
                trades.append(
                    replace(
                        trade,
                        quality_state=(
                            "REJECTED"
                            if trade.quality_state == "REJECTED"
                            else "PENDING_REVIEW"
                        ),
                        resolution_reason=_append_gate_reason(
                            trade.resolution_reason,
                            "NON_AGGREGATE_FILL_EXCEEDS_REMAINING_ROOT_QUANTITY",
                        ),
                    )
                )
                continue
            filled[root_key] = already_filled + trade.quantity
            trades.append(trade)
            continue
        if not trade.is_aggregate and trade.confirmation_kind != "COUNTERPARTY_EXPLICIT_REPLY_TRADE":
            already_filled = filled.get(root_key, 0)
            remaining = root.offer.quantity - already_filled
            explicit_first_fill_amendment = (
                already_filled == 0
                and trade.quantity_was_negotiated
                and trade.confirmation_kind
                in {
                    "RECIPROCAL_OFFERER_CONFIRMATION",
                    "SIBLING_RECIPROCAL_OFFERER_CONFIRMATION",
                    "RECIPROCAL_COUNTERPARTY_CONFIRMATION",
                }
            )
            if trade.quantity > remaining and not explicit_first_fill_amendment:
                trades.append(
                    replace(
                        trade,
                        quality_state=(
                            "REJECTED"
                            if trade.quality_state == "REJECTED"
                            else "PENDING_REVIEW"
                        ),
                        resolution_reason=_append_gate_reason(
                            trade.resolution_reason,
                            "NON_AGGREGATE_FILL_EXCEEDS_REMAINING_ROOT_QUANTITY",
                        ),
                    )
                )
                continue
            if trade.quality_state == "ELIGIBLE":
                filled[root_key] = already_filled + trade.quantity
        trades.append(trade)
    return trades


def coin_group_trade_observations(
    trades: Iterable[LinkedCoinGroupTrade],
    *,
    resolution_available_at_utc: str | None = None,
) -> list[MarketObservation]:
    """Project linked trades without raw message/reply/sender identifiers."""

    resolution_available = (
        normalize_utc(
            resolution_available_at_utc,
            field_name="coin_group_trade_resolution_available_at_utc",
        )
        if resolution_available_at_utc is not None
        else None
    )
    observations: list[MarketObservation] = []
    for trade in trades:
        commodity = trade.commodity_code or "UNRESOLVED"
        trade_available = normalize_utc(
            trade.available_at_utc,
            field_name="coin_group_trade_available_at_utc",
        )
        if resolution_available is not None and resolution_available < trade_available:
            raise ValueError("coin_group_trade_resolution_available_before_confirmation")
        observations.append(
            MarketObservation(
                event_key=derive_event_key(
                    "coin-group-trade-v1", trade.group_number, trade.root_offer_message_id, trade.confirmation_message_id
                ),
                source_code=f"GROUP_{trade.group_number}",
                source_family="GROUP",
                event_time_utc=trade.event_time_utc,
                available_at_utc=resolution_available or trade_available,
                instrument="COIN_" + commodity,
                market_label="GROUP_COIN_" + commodity,
                settlement_term=trade.settlement_term,
                trade_form=trade.trade_form,
                event_type="TRADE",
                side=trade.side,
                price=Decimal(trade.price_project_thousand_toman),
                price_unit="PROJECT_THOUSAND_TOMAN",
                currency="TOMAN",
                quantity=trade.quantity,
                quantity_unit="COIN_COUNT",
                parse_confidence=0.99 if trade.quality_state == "ELIGIBLE" else 0.65,
                parser_version=COIN_GROUP_TRADE_LINKER_VERSION,
                quality_state=trade.quality_state,
                quality_policy_version="coin-group-trade-link-v2",
                is_conditional=trade.is_conditional,
                attributes={
                    "group_number": trade.group_number,
                    "confirmation_kind": trade.confirmation_kind,
                    "is_aggregate": trade.is_aggregate,
                    "quantity_was_negotiated": trade.quantity_was_negotiated,
                    "condition_severity_score": trade.condition_severity_score,
                    "root_offer_event_key": derive_event_key(
                        "coin-group-offer-v1",
                        trade.group_number,
                        trade.root_offer_message_id,
                        0,
                    ).hex(),
                    "resolution_reason": trade.resolution_reason,
                    "field_evidence": {
                        "event_type": (trade.confirmation_kind,),
                        "instrument": ("ROOT_OFFER",),
                        "side": ("ROOT_OFFER",),
                        "price": ("EXACT_REPLY_BRANCH_LAST_AGREED_TERM",),
                        "quantity": ("EXACT_REPLY_BRANCH_LAST_AGREED_TERM",),
                        "settlement": ("ROOT_OR_EXPLICIT_REPLY_BRANCH",),
                        "trade_form": ("ROOT_OFFER",),
                        "conditional": ("ROOT_OFFER",),
                    },
                },
            )
        )
    return observations
