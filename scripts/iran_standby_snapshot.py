#!/usr/bin/env python3
"""Authenticated AES-256-GCM snapshot packager/unpacker for Iran Standby.

Packages a consistent PostgreSQL dump plus optional ``uploads`` directory into a
single authenticated encrypted bundle (``AES-256-GCM``) with SHA-256 manifest
verification, strict path-traversal containment, and bounded local retention.
Secrets are read strictly from a root-owned mode-0600 file and never logged.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BUNDLE_MAGIC = b"TBSTANDBY1\n"
NONCE_BYTES = 12
KEY_BYTES = 32


class StandbySnapshotError(RuntimeError):
    """Raised when snapshot encryption, integrity, or path safety fails."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def generate_key_file(key_path: Path, *, overwrite: bool = False) -> None:
    resolved = key_path.resolve()
    if resolved.exists() and not overwrite:
        raise StandbySnapshotError(f"Key file already exists: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    raw_key = os.urandom(KEY_BYTES)
    encoded = base64.urlsafe_b64encode(raw_key) + b"\n"
    fd = os.open(str(resolved), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(resolved, 0o600)


def _load_key(key_path: Path) -> bytes:
    resolved = key_path.resolve()
    if not resolved.is_file():
        raise StandbySnapshotError("Key file does not exist")
    mode = stat.S_IMODE(resolved.stat().st_mode)
    if mode & 0o077:
        raise StandbySnapshotError("Key file permissions are too open; expected 0600")
    raw_text = resolved.read_bytes().strip()
    try:
        key = base64.urlsafe_b64decode(raw_text)
    except Exception as exc:
        raise StandbySnapshotError("Invalid base64 key format") from exc
    if len(key) != KEY_BYTES:
        raise StandbySnapshotError("Invalid key length; expected 32 bytes")
    return key


def _atomic_write_bytes(target: Path, payload: bytes, mode: int = 0o600) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.tmp-")
    try:
        os.chmod(fd, mode)
        os.write(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, target)
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def pack_standby_snapshot(
    *,
    db_dump_file: Path,
    uploads_dir: Path | None,
    key_file: Path,
    output_dir: Path,
    keep_last: int = 3,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    key = _load_key(key_file)
    dump_resolved = db_dump_file.resolve()
    if not dump_resolved.is_file():
        raise StandbySnapshotError(f"DB dump file not found: {dump_resolved}")

    created_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snap_id = snapshot_id or f"standby-{created_at}"
    db_sha256 = _sha256_file(dump_resolved)

    tar_buf = io.BytesIO()
    upload_count = 0
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
        tar.add(str(dump_resolved), arcname="db/database.dump", recursive=False)
        if uploads_dir is not None and uploads_dir.exists():
            up_root = uploads_dir.resolve()
            for item in sorted(up_root.rglob("*")):
                if not item.is_file() or item.is_symlink():
                    continue
                rel = item.relative_to(up_root).as_posix()
                tar.add(str(item), arcname=f"uploads/{rel}", recursive=False)
                upload_count += 1

    plaintext = tar_buf.getvalue()
    plaintext_sha256 = _sha256_bytes(plaintext)

    aad_dict = {
        "schema": "iran-standby-snapshot/1.0",
        "snapshot_id": snap_id,
        "created_at_utc": created_at,
        "db_dump_sha256": db_sha256,
        "archive_plaintext_sha256": plaintext_sha256,
        "upload_file_count": upload_count,
    }
    aad_bytes = json.dumps(aad_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad_bytes)
    bundle_bytes = BUNDLE_MAGIC + nonce + ciphertext
    bundle_sha256 = _sha256_bytes(bundle_bytes)

    out_root = output_dir.resolve()
    bundle_name = f"{snap_id}.bundle.enc"
    bundle_path = out_root / bundle_name
    _atomic_write_bytes(bundle_path, bundle_bytes, mode=0o600)

    manifest = {
        **aad_dict,
        "bundle_filename": bundle_name,
        "bundle_sha256": bundle_sha256,
        "bundle_size_bytes": len(bundle_bytes),
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(out_root / f"{snap_id}.manifest.json", manifest_bytes, mode=0o600)
    _atomic_write_bytes(out_root / "latest.manifest.json", manifest_bytes, mode=0o600)

    # Bounded retention: keep at most keep_last encrypted bundles in output_dir
    if keep_last > 0:
        bundles = sorted(out_root.glob("standby-*.bundle.enc"))
        for stale_bundle in bundles[: max(0, len(bundles) - keep_last)]:
            stale_manifest = out_root / stale_bundle.name.replace(".bundle.enc", ".manifest.json")
            stale_bundle.unlink(missing_ok=True)
            if stale_manifest.exists():
                stale_manifest.unlink(missing_ok=True)

    return manifest


def _safe_extract_tar(tar: tarfile.TarFile, dest_root: Path) -> None:
    resolved_root = dest_root.resolve()
    prefix = str(resolved_root) + os.sep
    for member in tar.getmembers():
        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
            raise StandbySnapshotError(f"Forbidden tar entry type: {member.name!r}")
        if member.name.startswith("/") or ".." in Path(member.name).parts:
            raise StandbySnapshotError(f"Unsafe tar member path: {member.name!r}")
        dest_path = (resolved_root / member.name).resolve()
        if dest_path != resolved_root and not str(dest_path).startswith(prefix):
            raise StandbySnapshotError(f"Tar path escapes destination: {member.name!r}")
        if member.isdir():
            dest_path.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            extracted = tar.extractfile(member)
            if extracted is None:
                raise StandbySnapshotError(f"Unreadable tar file member: {member.name!r}")
            with extracted:
                _atomic_write_bytes(dest_path, extracted.read(), mode=0o600)


def unpack_standby_snapshot(
    *,
    bundle_file: Path,
    manifest_file: Path,
    key_file: Path,
    output_dir: Path,
) -> dict[str, Any]:
    key = _load_key(key_file)
    manifest = json.loads(manifest_file.resolve().read_text(encoding="utf-8"))
    bundle_bytes = bundle_file.resolve().read_bytes()

    if _sha256_bytes(bundle_bytes) != manifest.get("bundle_sha256"):
        raise StandbySnapshotError("Bundle SHA-256 mismatch against manifest")
    if not bundle_bytes.startswith(BUNDLE_MAGIC) or len(bundle_bytes) <= len(BUNDLE_MAGIC) + NONCE_BYTES:
        raise StandbySnapshotError("Invalid bundle header")

    aad_keys = (
        "schema",
        "snapshot_id",
        "created_at_utc",
        "db_dump_sha256",
        "archive_plaintext_sha256",
        "upload_file_count",
    )
    aad_dict = {k: manifest[k] for k in aad_keys}
    aad_bytes = json.dumps(aad_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")

    offset = len(BUNDLE_MAGIC)
    nonce = bundle_bytes[offset : offset + NONCE_BYTES]
    ciphertext = bundle_bytes[offset + NONCE_BYTES :]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad_bytes)
    except Exception as exc:
        raise StandbySnapshotError("AES-GCM authentication/decryption failed") from exc

    if _sha256_bytes(plaintext) != manifest.get("archive_plaintext_sha256"):
        raise StandbySnapshotError("Decrypted archive SHA-256 mismatch")

    out_root = output_dir.resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:gz") as tar:
        _safe_extract_tar(tar, out_root)

    extracted_dump = out_root / "db" / "database.dump"
    if not extracted_dump.is_file() or _sha256_file(extracted_dump) != manifest.get("db_dump_sha256"):
        raise StandbySnapshotError("Extracted DB dump SHA-256 verification failed")

    return {
        "verified": True,
        "snapshot_id": manifest["snapshot_id"],
        "db_dump_path": str(extracted_dump),
        "uploads_dir": str(out_root / "uploads"),
        "upload_file_count": manifest["upload_file_count"],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    kg = sub.add_parser("keygen", help="Generate a 256-bit mode-0600 standby encryption key")
    kg.add_argument("--key-file", type=Path, required=True)
    kg.add_argument("--overwrite", action="store_true")

    pk = sub.add_parser("pack", help="Encrypt and package DB dump + uploads")
    pk.add_argument("--db-dump-file", type=Path, required=True)
    pk.add_argument("--uploads-dir", type=Path, default=None)
    pk.add_argument("--key-file", type=Path, required=True)
    pk.add_argument("--output-dir", type=Path, required=True)
    pk.add_argument("--keep-last", type=int, default=3)

    up = sub.add_parser("unpack", help="Verify and decrypt a standby snapshot bundle")
    up.add_argument("--bundle", type=Path, required=True)
    up.add_argument("--manifest", type=Path, required=True)
    up.add_argument("--key-file", type=Path, required=True)
    up.add_argument("--output-dir", type=Path, required=True)

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.command == "keygen":
        generate_key_file(args.key_file, overwrite=args.overwrite)
        print(json.dumps({"status": "key_generated", "key_file": str(args.key_file.resolve())}))
        return 0
    if args.command == "pack":
        manifest = pack_standby_snapshot(
            db_dump_file=args.db_dump_file,
            uploads_dir=args.uploads_dir,
            key_file=args.key_file,
            output_dir=args.output_dir,
            keep_last=args.keep_last,
        )
        print(json.dumps(manifest, indent=2, sort_keys=True))
        return 0
    if args.command == "unpack":
        res = unpack_standby_snapshot(
            bundle_file=args.bundle,
            manifest_file=args.manifest,
            key_file=args.key_file,
            output_dir=args.output_dir,
        )
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    raise ValueError(f"Unsupported command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
