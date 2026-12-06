#!/usr/bin/env python3
"""Train the private melted-gold factor models from the read-only archive.

The command streams ``market_data.private_gold_scrubbed_offers`` and the
matched external macro feeds out of PostgreSQL with a ``readonly`` session and
parameterized SQL, builds the causal 5-minute bar matrix, trains Models A/B/C,
and writes research-only artefacts into ``--output-dir``.

Two safety rules are structural, not advisory:

* the output directory may never resolve inside the live estimator model tree
  nor into any path containing ``live`` unless ``--allow-custom-path`` is
  passed explicitly;
* the database password is read from ``MARKET_POSTGRES_PASSWORD_FILE`` and is
  never logged, echoed, or included in any artefact.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Iterable, Iterator, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import psycopg2  # noqa: E402

from core.market_intelligence.private_gold_factor_features import (  # noqa: E402
    DEFAULT_BAR_SECONDS,
    ExternalQuoteTick,
    ScrubbedOfferTick,
    build_causal_bar_dataset,
)
from core.market_intelligence.private_gold_factor_model import (  # noqa: E402
    DEFAULT_EMBARGO_SECONDS,
    DEFAULT_TRAIN_FRACTION,
    DEFAULT_VAL_FRACTION,
    SHAP_SAMPLE_CAP,
    train_and_explain_factor_models,
    write_research_artifacts,
)
from core.market_intelligence.private_gold_scrubber import (  # noqa: E402
    normalize_scrubber_text,
)


DEFAULT_OUTPUT_DIR = "/srv/trading-bot/market-data/research-models/private-gold-factor-v2"
LIVE_MODEL_ROOTS: tuple[Path, ...] = (Path("/srv/trading-bot/market-data/models"),)
LIVE_PATH_MARKER = "live"
DEFAULT_POSTGRES_HOST = "127.0.0.1"
DEFAULT_POSTGRES_PORT = "5432"
DEFAULT_POSTGRES_DB = "market_archive"
DEFAULT_POSTGRES_USER = "market_data"
DEFAULT_PASSWORD_FILE = "/srv/trading-bot/secure/market-data/postgres-password"
CURSOR_ITERSIZE = 20_000


class OutputPathRejected(RuntimeError):
    """Raised when the requested research directory is not isolated."""


def _epoch_bound(value: str | None, *, end_of_day: bool) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"not an ISO date: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    if end_of_day and len(text) <= 10:
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    return parsed.timestamp()


def resolve_output_dir(
    raw_path: str | Path,
    *,
    allow_custom_path: bool = False,
    live_roots: Sequence[Path] = LIVE_MODEL_ROOTS,
) -> Path:
    """Return the isolated research directory or refuse to run.

    ``allow_custom_path`` is the documented escape hatch: it accepts a caller
    supplied path but still resolves symlinks first, so a link into the live
    tree cannot smuggle a write past the guard.
    """

    text = str(raw_path or "").strip()
    if not text:
        raise OutputPathRejected("an explicit --output-dir is required")
    resolved = Path(text).expanduser().resolve()
    for root in live_roots:
        candidate = Path(root).expanduser()
        try:
            candidate_resolved = candidate.resolve()
        except OSError:  # pragma: no cover - unresolvable root is not a live root
            candidate_resolved = candidate
        if resolved == candidate_resolved or candidate_resolved in resolved.parents:
            raise OutputPathRejected(
                "refusing to write research artefacts inside the live estimator "
                "model tree; choose a research-models path or --allow-custom-path"
            )
    if not allow_custom_path and LIVE_PATH_MARKER in str(resolved).lower():
        raise OutputPathRejected(
            "refusing to write into a path containing 'live'; choose a "
            "research-models path or --allow-custom-path"
        )
    return resolved


def load_market_password() -> str:
    """Read the archive password from its root-only file (never from argv)."""

    path = Path(os.environ.get("MARKET_POSTGRES_PASSWORD_FILE", DEFAULT_PASSWORD_FILE))
    try:
        secret = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(
            f"market archive password file is unreadable: {path}"
        ) from exc
    if not secret:
        raise RuntimeError(f"market archive password file is empty: {path}")
    return secret


def connect_market_archive() -> Any:
    """Open a read-only session against the market archive."""

    connection = psycopg2.connect(
        host=os.environ.get("MARKET_POSTGRES_HOST", DEFAULT_POSTGRES_HOST),
        port=os.environ.get("MARKET_POSTGRES_PORT", DEFAULT_POSTGRES_PORT),
        dbname=os.environ.get("MARKET_POSTGRES_DB", DEFAULT_POSTGRES_DB),
        user=os.environ.get("MARKET_POSTGRES_USER", DEFAULT_POSTGRES_USER),
        password=load_market_password(),
        connect_timeout=30,
        application_name="private-gold-factor-research",
    )
    connection.set_session(readonly=True, autocommit=False)
    return connection


def _open_stream_cursor(connection: Any, name: str) -> Any:
    """Use a bounded server-side cursor when in a transaction; fallback for mocks."""

    if getattr(connection, "autocommit", True) is False:
        return connection.cursor(name=name)
    return connection.cursor()


OFFER_QUERY = """
SELECT o.occurred_at_utc,
       o.available_at_utc,
       o.trade_form,
       o.settlement,
       o.side,
       o.clean_price_toman,
       o.quantity_value,
       o.scrub_status,
       o.is_ml_spot_eligible,
       o.deferred_day_tag
FROM market_data.private_gold_scrubbed_offers AS o
WHERE (%(min_epoch)s::double precision IS NULL
       OR o.occurred_at_utc >= to_timestamp(%(min_epoch)s::double precision))
  AND (%(max_epoch)s::double precision IS NULL
       OR o.occurred_at_utc <= to_timestamp(%(max_epoch)s::double precision))
"""

# Only used by ``--with-raw-gram-codes``: it joins the encrypted research raw
# message so the gram weight inside ``توضیحات`` can be parsed.  The plaintext is
# decrypted in memory and dropped immediately; nothing is logged or persisted.
GRAM_OFFER_QUERY = """
SELECT o.occurred_at_utc,
       o.available_at_utc,
       o.trade_form,
       o.settlement,
       o.side,
       o.clean_price_toman,
       o.quantity_value,
       o.scrub_status,
       o.is_ml_spot_eligible,
       o.deferred_day_tag,
       m.ciphertext,
       m.encryption_key_id
FROM market_data.private_gold_scrubbed_offers AS o
JOIN market_data.market_facts AS f
  ON f.fact_id = o.fact_id
LEFT JOIN market_data.research_fact_raw_messages AS r
  ON r.fact_id = f.fact_id
 AND r.fact_revision = f.fact_revision
 AND r.raw_role = 'OFFER_TEXT'
LEFT JOIN market_data.research_raw_messages AS m
  ON m.raw_message_key = r.raw_message_key
 AND m.plaintext_hash = r.plaintext_hash
WHERE (%(min_epoch)s::double precision IS NULL
       OR o.occurred_at_utc >= to_timestamp(%(min_epoch)s::double precision))
  AND (%(max_epoch)s::double precision IS NULL
       OR o.occurred_at_utc <= to_timestamp(%(max_epoch)s::double precision))
"""

# ``130 گرم`` / ``650گرم`` / ``250 گرم`` inside the description tail.
GRAM_WEIGHT_PATTERN = re.compile(r"(?<!\d)(\d{2,4})(?!\d)\s*گرم")


def extract_gram_weight_note(raw_text: str | None) -> int | None:
    """Gram weight encoded in an offer description, or ``None`` when absent."""

    if not raw_text:
        return None
    text = normalize_scrubber_text(raw_text)
    match = GRAM_WEIGHT_PATTERN.search(text)
    if match is None:
        return None
    try:
        weight = int(match.group(1))
    except ValueError:  # pragma: no cover - regex only captures digits
        return None
    return weight if 1 <= weight <= 10_000 else None

QUOTE_QUERY = """
WITH raw_ext AS (
    SELECT GREATEST(f.occurred_at_utc, f.available_at_utc) AS known_at_utc,
           f.occurred_at_utc,
           f.available_at_utc,
           CASE
               WHEN f.source_code = 'XAUUSD'
                    AND f.payload->>'instrument' = 'XAUUSD'
                   THEN 'XAUUSD'
               WHEN f.source_code = 'BINANCE_PAXG_PUBLIC_API'
                    AND f.payload->>'instrument' = 'PAXG_USD_PROXY'
                   THEN 'PAXG'
               WHEN f.source_code = 'WALLEX_PUBLIC_API'
                    AND f.payload->>'instrument' = 'USDT_IRT'
                   THEN 'USDT_TOMAN'
               WHEN f.source_code = 'USD_HERAT'
                    AND upper(coalesce(f.payload->>'settlement', '')) = 'TODAY'
                   THEN 'HERAT_TODAY'
               WHEN f.source_code = 'USD_HERAT'
                   THEN 'HERAT_TOMORROW'
               WHEN f.source_code = 'MELTED_AGGREGATE'
                    AND f.payload->>'instrument' = 'MELTED_GOLD_UNION'
                   THEN 'GOLD_UNION'
           END AS series,
           (f.payload->>'price_value')::double precision AS price
    FROM market_data.market_facts AS f
    WHERE f.source_code IN (
              'XAUUSD',
              'BINANCE_PAXG_PUBLIC_API',
              'WALLEX_PUBLIC_API',
              'USD_HERAT',
              'MELTED_AGGREGATE'
          )
      AND f.quality_state = 'ELIGIBLE'
      AND (
          f.fact_kind = 'EXTERNAL_QUOTE'
          OR (
              f.fact_kind = 'OBSERVATION'
              AND f.payload->>'event_type' IN ('REFERENCE', 'QUOTE', 'OFFER')
          )
      )
      AND f.payload ? 'price_value'
      AND (%(min_epoch)s::double precision IS NULL
           OR f.occurred_at_utc >= to_timestamp(%(min_epoch)s::double precision))
      AND (%(max_epoch)s::double precision IS NULL
           OR f.occurred_at_utc <= to_timestamp(%(max_epoch)s::double precision))
)
SELECT MAX(occurred_at_utc) AS occurred_at_utc,
       MAX(available_at_utc) AS available_at_utc,
       series,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY price) AS price
FROM raw_ext
WHERE series IS NOT NULL
  AND price > 0
GROUP BY series, floor(extract(epoch FROM known_at_utc) / 30.0)
"""

COIN_QUERY = """
SELECT MAX(f.occurred_at_utc) AS occurred_at_utc,
       MAX(f.available_at_utc) AS available_at_utc,
       'COIN_IMAM_TOMAN' AS series,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY (c.offered_price * 1000.0)::double precision) AS price
FROM market_data.coin_offers AS c
JOIN market_data.market_facts AS f ON f.fact_id = c.fact_id
WHERE c.instrument = 'COIN_IMAM'
  AND f.quality_state = 'ELIGIBLE'
  AND c.offered_price IS NOT NULL
  AND (%(min_epoch)s::double precision IS NULL
       OR f.occurred_at_utc >= to_timestamp(%(min_epoch)s::double precision))
  AND (%(max_epoch)s::double precision IS NULL
       OR f.occurred_at_utc <= to_timestamp(%(max_epoch)s::double precision))
GROUP BY floor(extract(epoch FROM GREATEST(f.occurred_at_utc, f.available_at_utc)) / 60.0)
"""


def _row_epoch(value: Any) -> float:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).timestamp()
    return float(value)


def stream_scrubbed_offers(
    connection: Any,
    min_epoch: float | None = None,
    max_epoch: float | None = None,
    *,
    with_raw_gram_codes: bool = False,
    decryptor: Any = None,
    warn: Callable[[str], None] | None = None,
) -> Iterator[ScrubbedOfferTick]:
    """Yield every scrubbed offer in the slice as a compact causal tick.

    ``with_raw_gram_codes`` additionally parses the gram weight from the
    encrypted description tail.  Without a research decryptor the gram note is
    simply absent, so the run degrades to the fast default path instead of
    failing.
    """

    parameters = {"min_epoch": min_epoch, "max_epoch": max_epoch}
    statement = GRAM_OFFER_QUERY if with_raw_gram_codes else OFFER_QUERY
    if with_raw_gram_codes and decryptor is None and warn is not None:
        warn(
            "research decryptor unavailable; gram-weight codes are skipped for "
            "this run"
        )
    with _open_stream_cursor(connection, "private_gold_factor_offers") as cursor:
        cursor.itersize = CURSOR_ITERSIZE
        cursor.execute(statement, parameters)
        for row in cursor:
            quantity = row[6]
            gram_weight_note: int | None = None
            if with_raw_gram_codes and decryptor is not None:
                envelope = row[10]
                if envelope is not None:
                    text = decryptor.decrypt(
                        envelope, stored_key_id=row[11]
                    )
                    if text is not None:
                        gram_weight_note = extract_gram_weight_note(text)
                        del text
            yield ScrubbedOfferTick(
                occurred_epoch=_row_epoch(row[0]),
                available_epoch=_row_epoch(row[1]),
                trade_form=str(row[2] or ""),
                settlement=str(row[3] or ""),
                side=str(row[4] or ""),
                clean_price_toman=(
                    int(row[5]) if row[5] is not None else None
                ),
                quantity=float(quantity) if quantity is not None else 0.0,
                scrub_status=str(row[7] or ""),
                is_ml_spot_eligible=bool(row[8]),
                deferred_day_tag=str(row[9]) if row[9] else None,
                gram_weight_note=gram_weight_note,
            )


def stream_external_quotes(
    connection: Any,
    min_epoch: float | None = None,
    max_epoch: float | None = None,
    *,
    warn: Callable[[str], None] | None = None,
) -> Iterator[ExternalQuoteTick]:
    """Yield the macro/cross-market quotes used by the parity decomposition.

    The Emami-coin feed is streamed by a separate statement because its table
    may be absent on a partial archive; a missing table degrades
    ``coin_imam_bubble_bps`` to zero instead of aborting a multi-hour run.
    """

    parameters = {"min_epoch": min_epoch, "max_epoch": max_epoch}
    statements: tuple[tuple[str, bool], ...] = (
        (QUOTE_QUERY, False),
        (COIN_QUERY, True),
    )
    for statement, optional in statements:
        try:
            cursor_name = (
                "private_gold_factor_coin" if optional else "private_gold_factor_quotes"
            )
            with _open_stream_cursor(connection, cursor_name) as cursor:
                cursor.itersize = CURSOR_ITERSIZE
                cursor.execute(statement, parameters)
                for row in cursor:
                    price = row[3]
                    if price is None:
                        continue
                    yield ExternalQuoteTick(
                        occurred_epoch=_row_epoch(row[0]),
                        available_epoch=_row_epoch(row[1]),
                        series=str(row[2] or ""),
                        price=float(price),
                    )
        except psycopg2.Error as exc:
            if not optional:
                raise
            if warn is not None:
                warn(f"coin feed unavailable, continuing without it: {type(exc).__name__}")


def run_training(
    output_dir: str | Path,
    *,
    offers: Iterable[ScrubbedOfferTick],
    quotes: Iterable[ExternalQuoteTick],
    bar_seconds: int = DEFAULT_BAR_SECONDS,
    require_min_offers: int = 2,
    train_frac: float = DEFAULT_TRAIN_FRACTION,
    val_frac: float = DEFAULT_VAL_FRACTION,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_estimators: int = 1_200,
    early_stopping_rounds: int = 60,
    n_jobs: int = 4,
    shap_max_samples: int = SHAP_SAMPLE_CAP,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Build the dataset, train Models A/B/C, and persist research artefacts."""

    emit = log or (lambda message: None)
    started = time.time()
    offer_list = list(offers)
    quote_list = list(quotes)
    emit(f"streamed {len(offer_list)} offers and {len(quote_list)} external quotes")
    dataset = build_causal_bar_dataset(
        offer_list,
        quote_list,
        bar_seconds=int(bar_seconds),
        require_min_offers=int(require_min_offers),
    )
    emit(f"built {len(dataset)} causal bars in {time.time() - started:.1f}s")
    if len(dataset) < 50:
        raise RuntimeError(
            "not enough causal bars for a purged train/validation/test split"
        )
    result = train_and_explain_factor_models(
        dataset,
        train_frac=train_frac,
        val_frac=val_frac,
        embargo_seconds=embargo_seconds,
        n_estimators=int(n_estimators),
        early_stopping_rounds=int(early_stopping_rounds),
        n_jobs=int(n_jobs),
        shap_max_samples=int(shap_max_samples),
        offers=offer_list,
    )
    paths = write_research_artifacts(output_dir, result)
    emit(f"wrote {len(paths)} research artefacts into {output_dir}")
    report = result["report"]
    summary = {
        "dataset": report["dataset"],
        "purged_split": report["purged_split"],
        "model_metrics": {
            name: payload.get("test", payload)
            for name, payload in report["evaluation"]["models"].items()
        },
        "summary": report["summary"],
        "model_c_forecast_15m": report["model_c_forecast_15m"],
        "multi_horizon_models": {
            horizon: {
                key: value
                for key, value in block.items()
                if key
                in {
                    "horizon_seconds",
                    "embargo_seconds",
                    "enabled",
                    "skipped_reason",
                    "train_rows",
                    "val_rows",
                    "test_rows",
                    "embargo_at_least_horizon",
                    "train_label_clears_val_start",
                    "val_label_clears_test_start",
                }
                or (
                    isinstance(value, dict)
                    and key in {"basis_change", "price_return"}
                )
            }
            for horizon, block in report["multi_horizon_models"][
                "horizons"
            ].items()
        },
        "submarket_spread_models": {
            key: {
                field: value
                for field, value in block.items()
                if field
                in {
                    "model",
                    "enabled",
                    "skipped_reason",
                    "mae_bps",
                    "mae_toman",
                    "median_spread_bps",
                    "observed_rows",
                    "test_rows",
                }
            }
            for key, block in report["submarket_spread_models"][
                "submarkets"
            ].items()
        },
        "forensic_syndicate_pulse": {
            "persistent_abnormal_motifs": len(
                report["forensic_syndicate_pulse_report"].get(
                    "persistent_abnormal_motifs", []
                )
            ),
            "rotating_regime_motifs": len(
                report["forensic_syndicate_pulse_report"].get(
                    "rotating_regime_motifs", []
                )
            ),
            "silent_ignition_audit": {
                key: report["forensic_syndicate_pulse_report"]
                .get("silent_ignition_audit", {})
                .get(key)
                for key in (
                    "candidate_bars",
                    "persisted_share_pct",
                    "reverted_share_pct",
                )
            },
        },
        "artifacts": paths,
        "elapsed_seconds": time.time() - started,
    }
    return summary

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Train private melted-gold factor models (Models A/B/C) from the "
            "read-only market archive into an isolated research directory."
        )
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help=f"isolated research directory (recommended: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--allow-custom-path",
        action="store_true",
        help="accept an output directory that would otherwise be refused",
    )
    parser.add_argument("--bar-seconds", type=int, default=DEFAULT_BAR_SECONDS)
    parser.add_argument("--min-date", default=None, help="optional ISO lower bound")
    parser.add_argument("--max-date", default=None, help="optional ISO upper bound")
    parser.add_argument("--require-min-offers", type=int, default=2)
    parser.add_argument("--n-estimators", type=int, default=1_200)
    parser.add_argument("--early-stopping-rounds", type=int, default=60)
    parser.add_argument("--n-jobs", type=int, default=4)
    parser.add_argument("--shap-max-samples", type=int, default=SHAP_SAMPLE_CAP)
    parser.add_argument(
        "--embargo-seconds", type=int, default=DEFAULT_EMBARGO_SECONDS
    )
    parser.add_argument("--train-frac", type=float, default=DEFAULT_TRAIN_FRACTION)
    parser.add_argument("--val-frac", type=float, default=DEFAULT_VAL_FRACTION)
    parser.add_argument(
        "--with-raw-gram-codes",
        action="store_true",
        help=(
            "also parse the gram weight (e.g. 130g / 250g / 650g) from the "
            "encrypted offer description; requires the research archive key"
        ),
    )
    parser.add_argument(
        "--quiet", action="store_true", help="only print the final JSON summary"
    )
    return parser


def _research_decryptor(warn: Callable[[str], None]) -> Any:
    """Best-effort research decryptor for ``--with-raw-gram-codes``.

    The key never leaves its root-only file; a missing key degrades to the fast
    path with a warning instead of aborting the run.
    """

    try:
        from scripts.scrub_private_gold_history import ResearchEnvelopeDecryptor
    except Exception as exc:  # noqa: BLE001 - optional research dependency
        warn(f"research decryptor unavailable: {type(exc).__name__}")
        return None
    try:
        decryptor = ResearchEnvelopeDecryptor.from_environment()
    except Exception as exc:  # noqa: BLE001 - missing or invalid key file
        warn(f"research key unavailable: {type(exc).__name__}")
        return None
    if decryptor is None:
        warn("research key file not present; gram-weight codes are skipped")
    return decryptor


def _compact_summary(summary: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    metrics = summary.get("model_metrics", {})
    return {
        "status": "ok",
        "output_dir": str(output_dir),
        "artifacts": summary.get("artifacts", {}),
        "bars": summary.get("dataset", {}).get("bars"),
        "purged_split": summary.get("purged_split", {}),
        "model_mae_bps": {
            name: payload.get("mae_bps")
            for name, payload in metrics.items()
            if isinstance(payload, dict)
        },
        "model_c_forecast_15m": {
            key: summary.get("model_c_forecast_15m", {}).get(key)
            for key in ("mae_bps", "ic_spearman", "directional_accuracy")
        },
        "multi_horizon_models": summary.get("multi_horizon_models", {}),
        "submarket_spread_models": summary.get("submarket_spread_models", {}),
        "forensic_syndicate_pulse": summary.get("forensic_syndicate_pulse", {}),
        "summary": summary.get("summary", {}),
        "elapsed_seconds": summary.get("elapsed_seconds"),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        output_dir = resolve_output_dir(
            args.output_dir, allow_custom_path=bool(args.allow_custom_path)
        )
    except OutputPathRejected as exc:
        print(f"output path rejected: {exc}", file=sys.stderr)
        return 2
    try:
        min_epoch = _epoch_bound(args.min_date, end_of_day=False)
        max_epoch = _epoch_bound(args.max_date, end_of_day=True)
    except ValueError as exc:
        print(f"invalid date bound: {exc}", file=sys.stderr)
        return 2

    def note(message: str) -> None:
        if not args.quiet:
            print(message, file=sys.stderr)

    connection = connect_market_archive()
    try:
        decryptor = None
        if bool(args.with_raw_gram_codes):
            decryptor = _research_decryptor(note)
        offers = stream_scrubbed_offers(
            connection,
            min_epoch,
            max_epoch,
            with_raw_gram_codes=bool(args.with_raw_gram_codes),
            decryptor=decryptor,
            warn=note,
        )
        quotes = stream_external_quotes(
            connection, min_epoch, max_epoch, warn=note
        )
        summary = run_training(
            output_dir,
            offers=offers,
            quotes=quotes,
            bar_seconds=int(args.bar_seconds),
            require_min_offers=int(args.require_min_offers),
            train_frac=float(args.train_frac),
            val_frac=float(args.val_frac),
            embargo_seconds=int(args.embargo_seconds),
            n_estimators=int(args.n_estimators),
            early_stopping_rounds=int(args.early_stopping_rounds),
            n_jobs=int(args.n_jobs),
            shap_max_samples=int(args.shap_max_samples),
            log=note,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"training failed: {exc}", file=sys.stderr)
        return 1
    finally:
        close = getattr(connection, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - closing must never mask a result
                pass
    print(json.dumps(_compact_summary(summary, output_dir), ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
