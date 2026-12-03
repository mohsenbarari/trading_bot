#!/usr/bin/env python3
"""Scrub archived private melted-gold offers into a new projection table.

The command never rewrites ``market_data.market_facts``.  It reads every
``PRIVATE_GOLD_OFFER`` fact, decrypts the archived raw text only far enough to
extract privacy-minimized description signals, classifies the headline price
with the bounded sliding-window scrubber, and (with ``--apply``) publishes the
result into ``market_data.private_gold_scrubbed_offers``.

Two properties matter for a 2.25M-row corpus:

* the reader is a server-side named cursor with ``itersize`` batching, and each
  decrypted message is discarded immediately, so raw text is never retained;
* the classification pass uses per-book two-pointer windows capped at 51 nearest
  neighbours, so the whole run stays linear in the row count.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Iterator, Mapping, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.private_gold_scrubber import (  # noqa: E402
    QUARANTINED_OUTLIER,
    SCRUBBER_VERSION,
    DescriptionSignals,
    ScrubOfferInput,
    ScrubOfferResult,
    extract_description_signals,
    scrub_private_gold_offers,
)


DEFAULT_POSTGRES_HOST = "127.0.0.1"
DEFAULT_POSTGRES_PORT = "5432"
DEFAULT_POSTGRES_DB = "market_archive"
DEFAULT_POSTGRES_USER = "market_data"
DEFAULT_PASSWORD_FILE = "/srv/trading-bot/secure/market-data/postgres-password"
DEFAULT_RESEARCH_KEY_FILE = "/srv/trading-bot/secure/market-data/research-archive.key"
DEFAULT_RESEARCH_KEY_ID = "market-research:v1"
READER_ITERSIZE = 10_000
WRITE_BATCH_SIZE = 5_000
SAMPLE_LIMIT = 10

ENVELOPE_MAGIC = b"research-archive-v1\0"
_ENCRYPTION_CONTEXT = b"research-archive/encryption/v1"
_AUTHENTICATION_CONTEXT = b"research-archive/authentication/v1"
_TAG_BYTES = 32
_NONCE_BYTES = 16

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS market_data.private_gold_scrubbed_offers (
    fact_id BYTEA PRIMARY KEY,
    occurred_at_utc TIMESTAMPTZ NOT NULL,
    available_at_utc TIMESTAMPTZ NOT NULL,
    trade_form TEXT NOT NULL,
    settlement TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity_value NUMERIC,
    raw_price_toman BIGINT NOT NULL,
    clean_price_toman BIGINT,
    scrub_status TEXT NOT NULL,
    offset_toman BIGINT NOT NULL DEFAULT 0,
    reference_price_toman BIGINT,
    confidence REAL NOT NULL,
    is_ml_spot_eligible BOOLEAN NOT NULL,
    deferred_day_tag TEXT,
    condition_tag TEXT,
    scrubbed_at_utc TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_pg_scrubbed_ml_time
    ON market_data.private_gold_scrubbed_offers (trade_form, settlement, side, occurred_at_utc)
    WHERE is_ml_spot_eligible = TRUE;

CREATE INDEX IF NOT EXISTS idx_pg_scrubbed_status
    ON market_data.private_gold_scrubbed_offers (scrub_status);
"""

OFFER_QUERY = """
SELECT o.fact_id,
       f.occurred_at_utc,
       f.available_at_utc,
       o.trade_form AS trade_form,
       o.settlement AS settlement,
       o.side AS side,
       o.offered_price AS offered_price_value,
       o.offered_quantity AS quantity_value,
       COALESCE('CONDITIONAL_MARKET_FACT' = ANY(f.quality_reason_codes), FALSE)
           AS is_conditional,
       m.ciphertext AS ciphertext,
       m.encryption_key_id AS encryption_key_id
FROM market_data.private_gold_offers AS o
JOIN market_data.market_facts AS f
  ON f.fact_id = o.fact_id
LEFT JOIN market_data.research_fact_raw_messages AS r
  ON r.fact_id = f.fact_id
 AND r.fact_revision = f.fact_revision
 AND r.raw_role = 'OFFER_TEXT'
LEFT JOIN market_data.research_raw_messages AS m
  ON m.raw_message_key = r.raw_message_key
 AND m.plaintext_hash = r.plaintext_hash
"""

INSERT_SQL = """
INSERT INTO market_data.private_gold_scrubbed_offers (
    fact_id,occurred_at_utc,available_at_utc,trade_form,settlement,side,
    quantity_value,raw_price_toman,clean_price_toman,scrub_status,offset_toman,
    reference_price_toman,confidence,is_ml_spot_eligible,deferred_day_tag,
    condition_tag
) VALUES %s
ON CONFLICT (fact_id) DO UPDATE SET
    occurred_at_utc=EXCLUDED.occurred_at_utc,
    available_at_utc=EXCLUDED.available_at_utc,
    trade_form=EXCLUDED.trade_form,
    settlement=EXCLUDED.settlement,
    side=EXCLUDED.side,
    quantity_value=EXCLUDED.quantity_value,
    raw_price_toman=EXCLUDED.raw_price_toman,
    clean_price_toman=EXCLUDED.clean_price_toman,
    scrub_status=EXCLUDED.scrub_status,
    offset_toman=EXCLUDED.offset_toman,
    reference_price_toman=EXCLUDED.reference_price_toman,
    confidence=EXCLUDED.confidence,
    is_ml_spot_eligible=EXCLUDED.is_ml_spot_eligible,
    deferred_day_tag=EXCLUDED.deferred_day_tag,
    condition_tag=EXCLUDED.condition_tag,
    scrubbed_at_utc=clock_timestamp()
"""


class ScrubbingError(RuntimeError):
    """A content-free failure: no secret, price text, or identity is included."""


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _read_secret_file(path: Path) -> bytes:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
            raise ScrubbingError("secret_file_unavailable")
        return path.read_bytes().strip()
    except OSError as exc:
        raise ScrubbingError("secret_file_unavailable") from exc


def _load_master_key(path: Path) -> bytes:
    supplied = _read_secret_file(path)
    candidates = [supplied]
    try:
        candidates.insert(0, base64.b64decode(supplied, validate=True))
    except (ValueError, binascii.Error):
        pass
    for candidate in candidates:
        if 32 <= len(candidate) <= 128:
            return candidate
    raise ScrubbingError("research_key_invalid")


class _OpenSslAes256Ctr:
    """Fast hardware-accelerated AES-256-CTR via OpenSSL libcrypto."""

    __slots__ = ("_lib", "_cipher")

    def __init__(self) -> None:
        import ctypes
        import ctypes.util

        lib_name = ctypes.util.find_library("crypto") or "libcrypto.so.3"
        lib = ctypes.CDLL(lib_name)
        lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        lib.EVP_aes_256_ctr.restype = ctypes.c_void_p
        lib.EVP_DecryptInit_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.EVP_DecryptInit_ex.restype = ctypes.c_int
        lib.EVP_DecryptUpdate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.EVP_DecryptUpdate.restype = ctypes.c_int
        lib.EVP_DecryptFinal_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.EVP_DecryptFinal_ex.restype = ctypes.c_int
        cipher = lib.EVP_aes_256_ctr()
        if not cipher:
            raise ScrubbingError("openssl_aes_256_ctr_unavailable")
        self._lib = lib
        self._cipher = cipher

    def decrypt(self, key: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
        import ctypes

        ctx = self._lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise ScrubbingError("openssl_ctx_alloc_failed")
        try:
            if (
                self._lib.EVP_DecryptInit_ex(
                    ctx, self._cipher, None, key, nonce
                )
                != 1
            ):
                raise ScrubbingError("openssl_decrypt_init_failed")
            out = ctypes.create_string_buffer(len(ciphertext) + 16)
            out_len = ctypes.c_int(0)
            if (
                self._lib.EVP_DecryptUpdate(
                    ctx, out, ctypes.byref(out_len), ciphertext, len(ciphertext)
                )
                != 1
            ):
                raise ScrubbingError("openssl_decrypt_update_failed")
            final_len = ctypes.c_int(0)
            if (
                self._lib.EVP_DecryptFinal_ex(
                    ctx,
                    ctypes.byref(out, out_len.value),
                    ctypes.byref(final_len),
                )
                != 1
            ):
                raise ScrubbingError("openssl_decrypt_final_failed")
            return out.raw[: out_len.value + final_len.value]
        finally:
            self._lib.EVP_CIPHER_CTX_free(ctx)


def _build_aes256_ctr_fn():
    """Choose C-speed cryptography, then OpenSSL libcrypto, then pure pyaes."""

    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        def _decrypt_cryptography(
            key: bytes, nonce: bytes, ciphertext: bytes | memoryview
        ) -> bytes:
            dec = Cipher(algorithms.AES(key), modes.CTR(nonce)).decryptor()
            return dec.update(ciphertext) + dec.finalize()

        return _decrypt_cryptography
    except ImportError:
        pass
    try:
        openssl = _OpenSslAes256Ctr()

        def _decrypt_openssl(
            key: bytes, nonce: bytes, ciphertext: bytes | memoryview
        ) -> bytes:
            raw_ct = (
                ciphertext.tobytes()
                if isinstance(ciphertext, memoryview)
                else bytes(ciphertext)
            )
            return openssl.decrypt(key, nonce, raw_ct)

        return _decrypt_openssl
    except Exception:
        pass
    try:
        import pyaes

        def _decrypt_pyaes(
            key: bytes, nonce: bytes, ciphertext: bytes | memoryview
        ) -> bytes:
            ctr = pyaes.Counter(initial_value=int.from_bytes(nonce, "big"))
            raw_ct = (
                ciphertext.tobytes()
                if isinstance(ciphertext, memoryview)
                else bytes(ciphertext)
            )
            return pyaes.AESModeOfOperationCTR(key, counter=ctr).decrypt(raw_ct)

        return _decrypt_pyaes
    except ImportError as exc:
        raise ScrubbingError("research_cipher_unavailable") from exc


class ResearchEnvelopeDecryptor:
    """AES-256-CTR reader for the research archive envelope.

    The layout and key schedule match :mod:`core.market_intelligence
    .research_archive` exactly: ``magic + nonce(16) + ciphertext + tag(32)``
    with the encryption key derived by HMAC-SHA256 from the master secret.
    """

    __slots__ = (
        "_encryption_key",
        "_authentication_key",
        "_key_id",
        "_decrypt_ctr",
    )

    def __init__(self, master_key: bytes, *, key_id: str) -> None:
        if len(master_key) < 32:
            raise ScrubbingError("research_key_too_short")
        self._decrypt_ctr = _build_aes256_ctr_fn()
        self._encryption_key = hmac.new(
            master_key, _ENCRYPTION_CONTEXT, sha256
        ).digest()
        self._authentication_key = hmac.new(
            master_key, _AUTHENTICATION_CONTEXT, sha256
        ).digest()
        self._key_id = str(key_id)

    @classmethod
    def from_environment(cls) -> "ResearchEnvelopeDecryptor | None":
        key_path = Path(
            _env("MARKET_RESEARCH_ENCRYPTION_KEY_FILE", DEFAULT_RESEARCH_KEY_FILE)
        )
        if not key_path.exists():
            return None
        return cls(
            _load_master_key(key_path),
            key_id=_env("MARKET_RESEARCH_ENCRYPTION_KEY_ID", DEFAULT_RESEARCH_KEY_ID),
        )

    def decrypt(
        self, envelope: bytes | memoryview, *, stored_key_id: str | None
    ) -> str | None:
        """Return plaintext, or None when this envelope cannot be trusted."""

        if stored_key_id is not None and str(stored_key_id) != self._key_id:
            return None
        minimum = len(ENVELOPE_MAGIC) + _NONCE_BYTES + _TAG_BYTES + 1
        view = memoryview(envelope)
        if len(view) < minimum or view[: len(ENVELOPE_MAGIC)].tobytes() != ENVELOPE_MAGIC:
            return None
        payload = view[len(ENVELOPE_MAGIC) :]
        nonce = payload[:_NONCE_BYTES].tobytes()
        body = payload[_NONCE_BYTES:]
        ciphertext = body[:-_TAG_BYTES]
        supplied_tag = body[-_TAG_BYTES:].tobytes()
        mac = hmac.new(self._authentication_key, digestmod=sha256)
        mac.update(ENVELOPE_MAGIC)
        mac.update(b"RAW_TEXT\0")
        mac.update(self._key_id.encode("ascii"))
        mac.update(b"\0")
        mac.update(nonce)
        mac.update(ciphertext)
        if not hmac.compare_digest(supplied_tag, mac.digest()):
            return None
        try:
            return self._decrypt_ctr(
                self._encryption_key, nonce, ciphertext
            ).decode("utf-8")
        except UnicodeDecodeError:
            return None


@dataclass(frozen=True, slots=True)
class ArchivedOffer:
    """One archived fact projected onto the scrubber input contract."""

    fact_id: bytes
    occurred_at_utc: datetime
    available_at_utc: datetime
    offer: ScrubOfferInput


def _connection_parameters() -> dict[str, Any]:
    return {
        "host": _env("MARKET_POSTGRES_HOST", DEFAULT_POSTGRES_HOST),
        "port": int(_env("MARKET_POSTGRES_PORT", DEFAULT_POSTGRES_PORT)),
        "dbname": _env("MARKET_POSTGRES_DB", DEFAULT_POSTGRES_DB),
        "user": _env("MARKET_POSTGRES_USER", DEFAULT_POSTGRES_USER),
    }


def connect():
    """Open the archive connection; ``psycopg2`` stays optional for ``--help``."""

    try:
        import psycopg2
    except ImportError as exc:
        raise ScrubbingError("psycopg2_unavailable") from exc
    password = _read_secret_file(
        Path(_env("MARKET_POSTGRES_PASSWORD_FILE", DEFAULT_PASSWORD_FILE))
    ).decode("utf-8", "strict").strip()
    return psycopg2.connect(
        password=password,
        application_name="private-gold-scrubber",
        **_connection_parameters(),
    )


def _aware(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ScrubbingError("archive_timestamp_timezone_required")
    return parsed.astimezone(timezone.utc)


def _price_toman(value: Any) -> int | None:
    try:
        price = int(str(value).strip().split(".")[0])
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _quantity_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return str(int(text.split(".")[0]))
    except ValueError:
        return None


def _iter_offer_rows(connection, *, limit: int | None) -> Iterator[Any]:
    """Server-side named cursor keeps the 2.25M-row read bounded."""

    query = OFFER_QUERY + (" LIMIT %s" if limit is not None else "")
    parameters: tuple[Any, ...] = (int(limit),) if limit is not None else ()
    with connection.cursor(name="private_gold_scrub_reader") as cursor:
        cursor.itersize = READER_ITERSIZE
        cursor.execute(query, parameters)
        for row in cursor:
            yield row


def _unpack_offer_row(
    row: Any,
) -> tuple[Any, Any, Any, Any, Any, Any, Any, Any, Any, Any, Any]:
    """Support native psycopg2 positional tuple rows and dict test doubles."""

    if isinstance(row, Mapping):
        return (
            row["fact_id"],
            row["occurred_at_utc"],
            row["available_at_utc"],
            row["trade_form"],
            row["settlement"],
            row["side"],
            row["offered_price_value"],
            row["quantity_value"],
            row["is_conditional"],
            row["ciphertext"],
            row["encryption_key_id"],
        )
    return (
        row[0],
        row[1],
        row[2],
        row[3],
        row[4],
        row[5],
        row[6],
        row[7],
        row[8],
        row[9],
        row[10],
    )


def iter_archived_offers(
    connection,
    *,
    limit: int | None = None,
    decryptor: ResearchEnvelopeDecryptor | None = None,
    stats: Counter | None = None,
) -> Iterator[ArchivedOffer]:
    """Yield scrubber inputs; decrypted text is dropped immediately."""

    counters = stats if stats is not None else Counter()
    for row in _iter_offer_rows(connection, limit=limit):
        (
            raw_fact_id,
            raw_occurred,
            raw_available,
            raw_trade_form,
            raw_settlement,
            raw_side,
            raw_offered_price,
            raw_quantity,
            raw_is_conditional,
            envelope,
            encryption_key_id,
        ) = _unpack_offer_row(row)
        trade_form = str(raw_trade_form or "").strip().upper()
        settlement = str(raw_settlement or "").strip().upper()
        side = str(raw_side or "").strip().upper()
        price = _price_toman(raw_offered_price)
        if not trade_form or not settlement or not side or price is None:
            counters["rows_skipped_invalid"] += 1
            continue
        signals = DescriptionSignals()
        if envelope is not None:
            counters["raw_envelopes"] += 1
            text = (
                decryptor.decrypt(envelope, stored_key_id=encryption_key_id)
                if decryptor is not None
                else None
            )
            if text is None:
                counters["raw_undecryptable"] += 1
            else:
                counters["raw_decrypted"] += 1
                signals = extract_description_signals(text)
                del text
        occurred = _aware(raw_occurred)
        available = _aware(raw_available)
        fact_bytes = bytes(raw_fact_id)
        yield ArchivedOffer(
            fact_id=fact_bytes,
            occurred_at_utc=occurred,
            available_at_utc=available,
            offer=ScrubOfferInput(
                fact_id=fact_bytes.hex(),
                occurred_epoch=occurred.timestamp(),
                occurred_at_utc=occurred.isoformat(timespec="seconds").replace(
                    "+00:00", "Z"
                ),
                available_at_utc=available.isoformat(timespec="seconds").replace(
                    "+00:00", "Z"
                ),
                trade_form=trade_form,
                settlement=settlement,
                side=side,
                raw_price_toman=price,
                quantity_value=_quantity_value(raw_quantity),
                is_conditional_fact=bool(raw_is_conditional),
                desc_signals=signals,
            ),
        )


def _signed(value: int) -> str:
    return f"{int(value):+d}"


def _sample(record: ArchivedOffer, result: ScrubOfferResult) -> dict[str, Any]:
    """Numerics only: no text, no actor, no raw identity."""

    return {
        "fact_digest_prefix": sha256(record.fact_id).hexdigest()[:12],
        "trade_form": result.trade_form,
        "settlement": result.settlement,
        "side": result.side,
        "scrub_status": result.scrub_status,
        "raw_price_toman": result.raw_price_toman,
        "clean_price_toman": result.clean_price_toman,
        "offset_toman": result.offset_toman,
        "reference_price_toman": result.reference_price_toman,
        "confidence": result.confidence,
    }


def build_report(
    records: Sequence[ArchivedOffer],
    results: Sequence[ScrubOfferResult],
    *,
    mode: str,
    stats: Counter,
    elapsed_seconds: float,
) -> dict[str, Any]:
    status_counts = Counter(result.scrub_status for result in results)
    offsets = Counter(
        _signed(result.offset_toman) for result in results if result.offset_toman
    )
    books = Counter(f"{result.trade_form}/{result.settlement}" for result in results)
    sides = Counter(
        f"{result.trade_form}/{result.settlement}/{result.side}" for result in results
    )
    samples: list[dict[str, Any]] = []
    for record, result in zip(records, results):
        if result.scrub_status == "CLEAN":
            continue
        samples.append(_sample(record, result))
        if len(samples) >= SAMPLE_LIMIT:
            break
    return {
        "status": "ok",
        "mode": mode,
        "scrubber_version": SCRUBBER_VERSION,
        "generated_at_utc": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "rows_read": len(records),
        "rows_skipped_invalid": stats.get("rows_skipped_invalid", 0),
        "raw_envelopes": stats.get("raw_envelopes", 0),
        "raw_decrypted": stats.get("raw_decrypted", 0),
        "raw_undecryptable": stats.get("raw_undecryptable", 0),
        "status_counts": dict(sorted(status_counts.items())),
        "offset_counts": dict(sorted(offsets.items())),
        "book_counts": dict(sorted(books.items())),
        "side_book_counts": dict(sorted(sides.items())),
        "ml_spot_eligible_rows": sum(
            1 for result in results if result.is_ml_spot_eligible
        ),
        "quarantined_rows": status_counts.get(QUARANTINED_OUTLIER, 0),
        "deferred_rows": sum(
            1 for result in results if result.deferred_day_tag is not None
        ),
        "conditional_rows": sum(
            1 for result in results if result.condition_tag is not None
        ),
        "explicit_description_price_rows": sum(
            1
            for record in records
            if record.offer.desc_signals.explicit_price_toman is not None
        ),
        "samples": samples,
        "elapsed_seconds": round(elapsed_seconds, 3),
    }


def apply_results(
    connection,
    records: Sequence[ArchivedOffer],
    results: Sequence[ScrubOfferResult],
) -> int:
    """Create/replace the scrubbed projection in bounded batches."""

    try:
        from psycopg2.extras import execute_values
    except ImportError as exc:  # pragma: no cover - image dependency gate
        raise ScrubbingError("psycopg2_unavailable") from exc
    written = 0
    total = min(len(records), len(results))
    with connection.cursor() as cursor:
        cursor.execute(TABLE_DDL)
        for offset in range(0, total, WRITE_BATCH_SIZE):
            end = min(offset + WRITE_BATCH_SIZE, total)
            chunk = [
                (
                    records[idx].fact_id,
                    records[idx].occurred_at_utc,
                    records[idx].available_at_utc,
                    results[idx].trade_form,
                    results[idx].settlement,
                    results[idx].side,
                    results[idx].quantity_value,
                    int(results[idx].raw_price_toman),
                    results[idx].clean_price_toman,
                    results[idx].scrub_status,
                    int(results[idx].offset_toman),
                    results[idx].reference_price_toman,
                    float(results[idx].confidence),
                    bool(results[idx].is_ml_spot_eligible),
                    results[idx].deferred_day_tag,
                    results[idx].condition_tag,
                )
                for idx in range(offset, end)
            ]
            if not chunk:
                continue
            execute_values(cursor, INSERT_SQL, chunk, page_size=WRITE_BATCH_SIZE)
            written += len(chunk)
    return written


def run(args: argparse.Namespace) -> dict[str, Any]:
    started = time.monotonic()
    stats: Counter = Counter()
    decryptor = ResearchEnvelopeDecryptor.from_environment()
    connection = connect()
    try:
        records = list(
            iter_archived_offers(
                connection,
                limit=args.limit,
                decryptor=decryptor,
                stats=stats,
            )
        )
        records.sort(key=lambda item: (item.offer.occurred_epoch, item.fact_id))
        results = scrub_private_gold_offers([record.offer for record in records])
        report = build_report(
            records,
            results,
            mode="apply" if args.apply else "dry-run",
            stats=stats,
            elapsed_seconds=time.monotonic() - started,
        )
        # End the long read transaction before any write so the projection is
        # never written under a 2.25M-row read snapshot.
        connection.rollback()
        if args.apply:
            report["rows_written"] = apply_results(connection, records, results)
            connection.commit()
        else:
            report["rows_written"] = 0
    finally:
        connection.close()
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return report


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Scrub archived private melted-gold offer prices into "
            "market_data.private_gold_scrubbed_offers."
        )
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="classify everything in memory and emit a JSON report only",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="create/replace the scrubbed projection rows and indexes",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="optional row limit for a quick smoke test",
    )
    parser.add_argument(
        "--report-json",
        type=Path,
        default=None,
        help="write the JSON summary report to this path",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer")
    return args


def _emit_report(report: dict[str, Any], path: Path | None) -> None:
    serialized = json.dumps(report, indent=2, sort_keys=True)
    if path is None:
        print(serialized)
        return
    path.write_text(serialized + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": report["status"],
                "mode": report["mode"],
                "rows_read": report["rows_read"],
                "rows_written": report.get("rows_written", 0),
                "report_json": str(path),
            },
            sort_keys=True,
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args)
    except ScrubbingError as error:
        print(
            json.dumps({"status": "failed", "error": str(error)}, sort_keys=True),
            file=sys.stderr,
        )
        return 2
    except Exception as error:  # pragma: no cover - CLI guard, content-free
        print(
            json.dumps(
                {"status": "failed", "error": type(error).__name__}, sort_keys=True
            ),
            file=sys.stderr,
        )
        return 2
    _emit_report(report, args.report_json)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
