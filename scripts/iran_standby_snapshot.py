#!/usr/bin/env python3
"""Authenticated AES-256-GCM snapshot & release transport via Arvan Object Storage.

Packages a consistent PostgreSQL dump plus optional ``uploads`` directory (or a
code/image release archive) into an authenticated encrypted bundle (``AES-256-GCM``)
with SHA-256 manifest verification, strict path-traversal containment, bounded
retention, and air-gapped S3-compatible Object Storage push/pull so Finland Primary
and Iran Standby never establish any direct network connection.

Secrets are read strictly from root-owned mode-0600 files and never logged.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

BUNDLE_MAGIC = b"TBSTANDBY1\n"
RELEASE_MAGIC = b"TBRELEASE1\n"
NONCE_BYTES = 12
KEY_BYTES = 32

ALLOWED_S3_HOSTS = frozenset(
    {
        "s3.ir-thr-at1.arvanstorage.ir",
        "production-sync-coin.s3.ir-thr-at1.arvanstorage.ir",
    }
)


class StandbySnapshotError(RuntimeError):
    """Raised when snapshot encryption, integrity, S3 transport, or fence safety fails."""


@dataclass(frozen=True)
class S3TransportConfig:
    endpoint_url: str
    region: str
    bucket: str
    access_key: str
    secret_key: str
    allow_loopback_http: bool = False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _require_mode_0600(path: Path, label: str) -> Path:
    resolved = path.resolve()
    if not resolved.is_file():
        raise StandbySnapshotError(f"{label} file does not exist: {resolved}")
    mode = stat.S_IMODE(resolved.stat().st_mode)
    if mode & 0o077:
        raise StandbySnapshotError(f"{label} file permissions are too open; expected 0600")
    return resolved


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
    resolved = _require_mode_0600(key_path, "Key")
    raw_text = resolved.read_bytes().strip()
    try:
        key = base64.urlsafe_b64decode(raw_text)
    except Exception as exc:
        raise StandbySnapshotError("Invalid base64 key format") from exc
    if len(key) != KEY_BYTES:
        raise StandbySnapshotError("Invalid key length; expected 32 bytes")
    return key


def load_s3_config(
    env_file: Path,
    *,
    allow_loopback_http: bool = False,
) -> S3TransportConfig:
    resolved = _require_mode_0600(env_file, "S3 credentials")
    values: dict[str, str] = {}
    for raw_line in resolved.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")

    endpoint = values.get("ARVAN_S3_ENDPOINT", "").rstrip("/")
    region = values.get("ARVAN_S3_REGION", "").strip()
    bucket = values.get("ARVAN_S3_BUCKET", "").strip()
    access_key = values.get("ARVAN_S3_ACCESS_KEY", "").strip()
    secret_key = values.get("ARVAN_S3_SECRET_KEY", "").strip()
    if not all((endpoint, region, bucket, access_key, secret_key)):
        raise StandbySnapshotError("Missing required ARVAN_S3_* fields in S3 env file")

    parsed = urllib.parse.urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    if host in {"127.0.0.1", "localhost"}:
        if not allow_loopback_http:
            raise StandbySnapshotError("Loopback S3 endpoint forbidden without test flag")
    else:
        if parsed.scheme != "https":
            raise StandbySnapshotError("S3 endpoint must use https://")
        if host not in ALLOWED_S3_HOSTS:
            raise StandbySnapshotError(f"S3 endpoint host is not in allowlist: {host}")

    return S3TransportConfig(
        endpoint_url=endpoint,
        region=region,
        bucket=bucket,
        access_key=access_key,
        secret_key=secret_key,
        allow_loopback_http=allow_loopback_http,
    )


def assert_env_write_fenced(env_file: Path) -> None:
    """Fail-closed guard: never overwrite Iran Standby DB when WEB_WRITE_FENCED=false."""
    resolved = env_file.resolve()
    if not resolved.is_file():
        raise StandbySnapshotError(f"Runtime env file not found for fence check: {resolved}")
    fenced_val: str | None = None
    for raw_line in resolved.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == "WEB_WRITE_FENCED":
            fenced_val = v.strip().strip('"').strip("'").lower()
    if fenced_val != "true":
        raise StandbySnapshotError(
            "Refusing standby restore: WEB_WRITE_FENCED must be 'true' on standby target"
        )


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


def _sigv4_sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _s3_request(
    cfg: S3TransportConfig,
    *,
    method: str,
    object_key: str = "",
    query: dict[str, str] | None = None,
    body: bytes = b"",
    content_type: str | None = None,
    timeout: float = 120.0,
) -> tuple[int, bytes]:
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    parsed = urllib.parse.urlparse(cfg.endpoint_url)
    host_header = parsed.netloc
    clean_key = object_key.lstrip("/")
    encoded_key = urllib.parse.quote(clean_key, safe="/-_.~")
    canonical_uri = f"/{urllib.parse.quote(cfg.bucket, safe='-_.~')}" + (
        f"/{encoded_key}" if encoded_key else ""
    )

    sorted_q = sorted((query or {}).items())
    canonical_qs = "&".join(
        f"{urllib.parse.quote(str(k), safe='-_.~')}={urllib.parse.quote(str(v), safe='-_.~')}"
        for k, v in sorted_q
    )

    payload_hash = _sha256_bytes(body)
    headers_to_sign = {
        "host": host_header,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        headers_to_sign["content-type"] = content_type

    sorted_hdr_items = sorted(headers_to_sign.items())
    canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted_hdr_items)
    signed_headers = ";".join(k for k, _ in sorted_hdr_items)

    canonical_request = (
        f"{method}\n{canonical_uri}\n{canonical_qs}\n"
        f"{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )
    credential_scope = f"{date_stamp}/{cfg.region}/s3/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n"
        f"{_sha256_bytes(canonical_request.encode('utf-8'))}"
    )
    signing_key = _sigv4_sign(
        _sigv4_sign(
            _sigv4_sign(
                _sigv4_sign(("AWS4" + cfg.secret_key).encode("utf-8"), date_stamp),
                cfg.region,
            ),
            "s3",
        ),
        "aws4_request",
    )
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={cfg.access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    url = f"{cfg.endpoint_url}{canonical_uri}" + (f"?{canonical_qs}" if canonical_qs else "")
    req_headers = {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": auth_header,
    }
    if content_type:
        req_headers["Content-Type"] = content_type

    req = urllib.request.Request(
        url,
        data=body if method in {"PUT", "POST"} else None,
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        raise StandbySnapshotError(
            f"S3 {method} /{clean_key} failed with HTTP {exc.code}"
        ) from exc
    except urllib.error.URLError as exc:
        raise StandbySnapshotError(f"S3 {method} /{clean_key} transport error") from exc


def s3_put_bytes(
    cfg: S3TransportConfig,
    object_key: str,
    payload: bytes,
    *,
    content_type: str = "application/octet-stream",
) -> None:
    status, _ = _s3_request(
        cfg,
        method="PUT",
        object_key=object_key,
        body=payload,
        content_type=content_type,
    )
    if status not in {200, 201, 204}:
        raise StandbySnapshotError(f"Unexpected S3 PUT status {status} for {object_key}")


def s3_get_bytes(cfg: S3TransportConfig, object_key: str) -> bytes:
    status, data = _s3_request(cfg, method="GET", object_key=object_key)
    if status != 200:
        raise StandbySnapshotError(f"Unexpected S3 GET status {status} for {object_key}")
    return data


def s3_delete_key(cfg: S3TransportConfig, object_key: str) -> None:
    status, _ = _s3_request(cfg, method="DELETE", object_key=object_key)
    if status not in {200, 202, 204}:
        raise StandbySnapshotError(f"Unexpected S3 DELETE status {status} for {object_key}")


def s3_list_keys(cfg: S3TransportConfig, prefix: str) -> list[str]:
    clean_prefix = prefix.lstrip("/")
    _, xml_bytes = _s3_request(
        cfg,
        method="GET",
        query={"list-type": "2", "max-keys": "500", "prefix": clean_prefix},
    )
    root = ET.fromstring(xml_bytes)
    keys: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("Contents"):
            k = next((c.text for c in elem if c.tag.endswith("Key")), None)
            if k:
                keys.append(k)
    return sorted(keys)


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


def push_snapshot_to_s3(
    *,
    s3_cfg: S3TransportConfig,
    manifest_file: Path,
    bundle_dir: Path | None = None,
    prefix: str = "lean-standby-v1",
    keep_last: int = 3,
) -> dict[str, Any]:
    manifest_resolved = manifest_file.resolve()
    manifest_bytes = manifest_resolved.read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    snap_id = str(manifest["snapshot_id"])
    bundle_name = Path(str(manifest["bundle_filename"])).name
    search_dir = (bundle_dir or manifest_resolved.parent).resolve()
    bundle_path = search_dir / bundle_name
    if not bundle_path.is_file():
        raise StandbySnapshotError(f"Bundle file missing for S3 push: {bundle_path}")

    bundle_bytes = bundle_path.read_bytes()
    if _sha256_bytes(bundle_bytes) != manifest.get("bundle_sha256"):
        raise StandbySnapshotError("Local bundle SHA-256 mismatch before S3 upload")

    clean_prefix = prefix.strip("/")
    snap_prefix = f"{clean_prefix}/snapshots" if clean_prefix else "snapshots"
    bundle_key = f"{snap_prefix}/{bundle_name}"
    versioned_manifest_key = f"{snap_prefix}/{snap_id}.manifest.json"
    latest_manifest_key = f"{snap_prefix}/latest.manifest.json"

    # Upload encrypted payload & immutable manifest first, then flip latest pointer atomically
    s3_put_bytes(s3_cfg, bundle_key, bundle_bytes, content_type="application/octet-stream")
    s3_put_bytes(s3_cfg, versioned_manifest_key, manifest_bytes, content_type="application/json")
    s3_put_bytes(s3_cfg, latest_manifest_key, manifest_bytes, content_type="application/json")

    pruned_keys: list[str] = []
    if keep_last > 0:
        all_keys = s3_list_keys(s3_cfg, f"{snap_prefix}/standby-")
        bundle_keys = sorted(k for k in all_keys if k.endswith(".bundle.enc"))
        protected_bundle = bundle_key
        stale_bundles = [
            k for k in bundle_keys[: max(0, len(bundle_keys) - keep_last)] if k != protected_bundle
        ]
        for sb in stale_bundles:
            s3_delete_key(s3_cfg, sb)
            pruned_keys.append(sb)
            sm = sb[: -len(".bundle.enc")] + ".manifest.json"
            if sm in all_keys:
                s3_delete_key(s3_cfg, sm)
                pruned_keys.append(sm)

    return {
        "status": "uploaded",
        "bucket": s3_cfg.bucket,
        "snapshot_id": snap_id,
        "bundle_key": bundle_key,
        "latest_manifest_key": latest_manifest_key,
        "bundle_size_bytes": len(bundle_bytes),
        "pruned_keys": pruned_keys,
    }


def pull_snapshot_from_s3(
    *,
    s3_cfg: S3TransportConfig,
    key_file: Path,
    output_dir: Path,
    prefix: str = "lean-standby-v1",
    state_file: Path | None = None,
    fenced_env_file: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    if fenced_env_file is not None:
        assert_env_write_fenced(fenced_env_file)

    clean_prefix = prefix.strip("/")
    snap_prefix = f"{clean_prefix}/snapshots" if clean_prefix else "snapshots"
    latest_manifest_key = f"{snap_prefix}/latest.manifest.json"

    manifest_bytes = s3_get_bytes(s3_cfg, latest_manifest_key)
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    snap_id = str(manifest["snapshot_id"])
    bundle_name = Path(str(manifest["bundle_filename"])).name

    if not force and state_file is not None and state_file.is_file():
        try:
            state_doc = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            state_doc = {}
        if state_doc.get("last_applied_snapshot_id") == snap_id:
            return {
                "status": "up_to_date",
                "snapshot_id": snap_id,
                "verified": True,
            }

    bundle_key = f"{snap_prefix}/{bundle_name}"
    bundle_bytes = s3_get_bytes(s3_cfg, bundle_key)

    out_root = output_dir.resolve()
    staging_dir = out_root / ".s3-staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = staging_dir / bundle_name
    manifest_path = staging_dir / f"{snap_id}.manifest.json"
    _atomic_write_bytes(bundle_path, bundle_bytes, mode=0o600)
    _atomic_write_bytes(manifest_path, manifest_bytes, mode=0o600)

    try:
        res = unpack_standby_snapshot(
            bundle_file=bundle_path,
            manifest_file=manifest_path,
            key_file=key_file,
            output_dir=out_root,
        )
    finally:
        bundle_path.unlink(missing_ok=True)

    return {
        "status": "downloaded",
        **res,
        "manifest_path": str(manifest_path),
    }


def push_release_archive_to_s3(
    *,
    s3_cfg: S3TransportConfig,
    archive_file: Path,
    release_id: str,
    key_file: Path,
    prefix: str = "lean-standby-v1",
) -> dict[str, Any]:
    key = _load_key(key_file)
    resolved_archive = archive_file.resolve()
    if not resolved_archive.is_file():
        raise StandbySnapshotError(f"Release archive not found: {resolved_archive}")
    safe_rel = "".join(c for c in release_id if c.isalnum() or c in "-_.")
    if not safe_rel:
        raise StandbySnapshotError("Invalid release_id")

    plaintext = resolved_archive.read_bytes()
    plaintext_sha256 = _sha256_bytes(plaintext)
    created_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    aad_dict = {
        "schema": "iran-standby-release/1.0",
        "release_id": safe_rel,
        "created_at_utc": created_at,
        "archive_plaintext_sha256": plaintext_sha256,
    }
    aad_bytes = json.dumps(aad_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad_bytes)
    bundle_bytes = RELEASE_MAGIC + nonce + ciphertext
    bundle_sha256 = _sha256_bytes(bundle_bytes)
    bundle_name = f"{safe_rel}.release.enc"

    manifest = {
        **aad_dict,
        "bundle_filename": bundle_name,
        "bundle_sha256": bundle_sha256,
        "bundle_size_bytes": len(bundle_bytes),
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    clean_prefix = prefix.strip("/")
    rel_prefix = f"{clean_prefix}/releases" if clean_prefix else "releases"
    s3_put_bytes(s3_cfg, f"{rel_prefix}/{bundle_name}", bundle_bytes)
    s3_put_bytes(
        s3_cfg, f"{rel_prefix}/{safe_rel}.manifest.json", manifest_bytes, content_type="application/json"
    )
    s3_put_bytes(
        s3_cfg, f"{rel_prefix}/latest.manifest.json", manifest_bytes, content_type="application/json"
    )
    return {
        "status": "release_uploaded",
        "bucket": s3_cfg.bucket,
        "release_id": safe_rel,
        "bundle_size_bytes": len(bundle_bytes),
        "latest_manifest_key": f"{rel_prefix}/latest.manifest.json",
    }


def pull_release_archive_from_s3(
    *,
    s3_cfg: S3TransportConfig,
    key_file: Path,
    output_archive_file: Path,
    prefix: str = "lean-standby-v1",
) -> dict[str, Any]:
    key = _load_key(key_file)
    clean_prefix = prefix.strip("/")
    rel_prefix = f"{clean_prefix}/releases" if clean_prefix else "releases"
    manifest_bytes = s3_get_bytes(s3_cfg, f"{rel_prefix}/latest.manifest.json")
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    bundle_name = Path(str(manifest["bundle_filename"])).name
    bundle_bytes = s3_get_bytes(s3_cfg, f"{rel_prefix}/{bundle_name}")

    if _sha256_bytes(bundle_bytes) != manifest.get("bundle_sha256"):
        raise StandbySnapshotError("Release bundle SHA-256 mismatch")
    if not bundle_bytes.startswith(RELEASE_MAGIC) or len(bundle_bytes) <= len(RELEASE_MAGIC) + NONCE_BYTES:
        raise StandbySnapshotError("Invalid release bundle header")

    aad_keys = ("schema", "release_id", "created_at_utc", "archive_plaintext_sha256")
    aad_dict = {k: manifest[k] for k in aad_keys}
    aad_bytes = json.dumps(aad_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    offset = len(RELEASE_MAGIC)
    nonce = bundle_bytes[offset : offset + NONCE_BYTES]
    ciphertext = bundle_bytes[offset + NONCE_BYTES :]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad_bytes)
    except Exception as exc:
        raise StandbySnapshotError("Release AES-GCM authentication/decryption failed") from exc
    if _sha256_bytes(plaintext) != manifest.get("archive_plaintext_sha256"):
        raise StandbySnapshotError("Decrypted release SHA-256 mismatch")

    _atomic_write_bytes(output_archive_file.resolve(), plaintext, mode=0o600)
    return {
        "status": "release_downloaded",
        "release_id": manifest["release_id"],
        "output_archive_file": str(output_archive_file.resolve()),
        "plaintext_size_bytes": len(plaintext),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    kg = sub.add_parser("keygen", help="Generate a 256-bit mode-0600 standby encryption key")
    kg.add_argument("--key-file", type=Path, required=True)
    kg.add_argument("--overwrite", action="store_true")

    pk = sub.add_parser("pack", help="Encrypt and package DB dump + uploads")
    pk.add_argument("--db-dump-file", "--db-dump", dest="db_dump_file", type=Path, required=True)
    pk.add_argument("--uploads-dir", type=Path, default=None)
    pk.add_argument("--key-file", type=Path, required=True)
    pk.add_argument("--output-dir", type=Path, required=True)
    pk.add_argument("--keep-last", type=int, default=3)

    up = sub.add_parser("unpack", help="Verify and decrypt a standby snapshot bundle")
    up.add_argument("--bundle", type=Path, required=True)
    up.add_argument("--manifest", type=Path, required=True)
    up.add_argument("--key-file", type=Path, required=True)
    up.add_argument("--output-dir", type=Path, required=True)

    ps3 = sub.add_parser("push-s3", help="Upload encrypted snapshot bundle & manifest to Arvan S3")
    ps3.add_argument("--s3-env-file", type=Path, required=True)
    ps3.add_argument("--manifest", type=Path, required=True)
    ps3.add_argument("--bundle-dir", type=Path, default=None)
    ps3.add_argument("--prefix", type=str, default="lean-standby-v1")
    ps3.add_argument("--keep-last", type=int, default=3)
    ps3.add_argument("--allow-loopback-http-for-test", action="store_true")

    pls3 = sub.add_parser("pull-s3", help="Download and decrypt latest snapshot from Arvan S3")
    pls3.add_argument("--s3-env-file", type=Path, required=True)
    pls3.add_argument("--key-file", type=Path, required=True)
    pls3.add_argument("--output-dir", type=Path, required=True)
    pls3.add_argument("--prefix", type=str, default="lean-standby-v1")
    pls3.add_argument("--state-file", type=Path, default=None)
    pls3.add_argument("--fenced-env-file", type=Path, default=None)
    pls3.add_argument("--force", action="store_true")
    pls3.add_argument("--allow-loopback-http-for-test", action="store_true")

    prs3 = sub.add_parser("push-release-s3", help="Encrypt and upload release archive to Arvan S3")
    prs3.add_argument("--s3-env-file", type=Path, required=True)
    prs3.add_argument("--archive-file", type=Path, required=True)
    prs3.add_argument("--release-id", type=str, required=True)
    prs3.add_argument("--key-file", type=Path, required=True)
    prs3.add_argument("--prefix", type=str, default="lean-standby-v1")
    prs3.add_argument("--allow-loopback-http-for-test", action="store_true")

    plrs3 = sub.add_parser("pull-release-s3", help="Download and decrypt latest release archive from Arvan S3")
    plrs3.add_argument("--s3-env-file", type=Path, required=True)
    plrs3.add_argument("--key-file", type=Path, required=True)
    plrs3.add_argument("--output-archive-file", type=Path, required=True)
    plrs3.add_argument("--prefix", type=str, default="lean-standby-v1")
    plrs3.add_argument("--allow-loopback-http-for-test", action="store_true")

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
    if args.command == "push-s3":
        s3_cfg = load_s3_config(
            args.s3_env_file, allow_loopback_http=args.allow_loopback_http_for_test
        )
        res = push_snapshot_to_s3(
            s3_cfg=s3_cfg,
            manifest_file=args.manifest,
            bundle_dir=args.bundle_dir,
            prefix=args.prefix,
            keep_last=args.keep_last,
        )
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    if args.command == "pull-s3":
        s3_cfg = load_s3_config(
            args.s3_env_file, allow_loopback_http=args.allow_loopback_http_for_test
        )
        res = pull_snapshot_from_s3(
            s3_cfg=s3_cfg,
            key_file=args.key_file,
            output_dir=args.output_dir,
            prefix=args.prefix,
            state_file=args.state_file,
            fenced_env_file=args.fenced_env_file,
            force=args.force,
        )
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    if args.command == "push-release-s3":
        s3_cfg = load_s3_config(
            args.s3_env_file, allow_loopback_http=args.allow_loopback_http_for_test
        )
        res = push_release_archive_to_s3(
            s3_cfg=s3_cfg,
            archive_file=args.archive_file,
            release_id=args.release_id,
            key_file=args.key_file,
            prefix=args.prefix,
        )
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    if args.command == "pull-release-s3":
        s3_cfg = load_s3_config(
            args.s3_env_file, allow_loopback_http=args.allow_loopback_http_for_test
        )
        res = pull_release_archive_from_s3(
            s3_cfg=s3_cfg,
            key_file=args.key_file,
            output_archive_file=args.output_archive_file,
            prefix=args.prefix,
        )
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    raise ValueError(f"Unsupported command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
