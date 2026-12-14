#!/usr/bin/env python3
"""ArvanCloud DNS-Only record management and Certbot DNS-01 hook helper.

The script talks to the ArvanCloud CDN 4.0 DNS API using only the Python 3
standard library.  It never prints, logs, or embeds the API key: authentication
material is normalized once and only ever sent inside the ``Authorization``
header of a single HTTP request.

Commands
--------
``list``            Print a sanitized JSON view of the zone records.
``ensure-a``        Create/update ``A`` records with ``cloud=false`` (DNS-Only).
``certbot-auth``    Create the ``_acme-challenge`` TXT record for Certbot.
``certbot-cleanup`` Remove the TXT record previously created by Certbot.

Secrets are read from a root-owned ``KEY=VALUE`` env file (default
``/srv/trading-bot/secrets/arvan_dns.env``); process environment variables
override file values when non-empty.
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_DOMAIN = "talahub.net"
DEFAULT_API_BASE = "https://napi.arvancloud.ir/cdn/4.0"
DEFAULT_ENV_FILE = "/srv/trading-bot/secrets/arvan_dns.env"
DEFAULT_STATE_DIR = "/run/certbot-arvan"
USER_AGENT = "trading-bot-arvan-dns/1.0"
REQUEST_TIMEOUT_SECONDS = 30
ACME_RECORD_TTL = 120
RECORD_TTL_MIN = 120
RECORD_TTL_MAX = 86400
DEFAULT_PROPAGATION_SECONDS = 25
MAX_PROPAGATION_SECONDS = 900

_DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_SUBDOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$")
_ACME_VALIDATION_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_MISSING_KEY_MESSAGE = "Missing or invalid Arvan DNS API key"


class ArvanDnsError(RuntimeError):
    """Raised for Arvan DNS configuration, transport, or record failures."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ArvanDnsConfig:
    """Resolved runtime configuration (never printed or serialized)."""

    __slots__ = ("api_key", "domain", "api_base")

    def __init__(self, api_key: str, domain: str, api_base: str) -> None:
        self.api_key = api_key
        self.domain = domain
        self.api_base = api_base


def _has_control_chars(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def normalize_arvan_auth_header(raw: str) -> str:
    """Return a safe ``Apikey <token>`` header value.

    Accepts either a bare key token or an ``Apikey <token>`` / ``apikey <token>``
    pair.  The raised error intentionally never echoes the received value or the
    token so the secret can never leak through stderr or exception handlers.
    """
    if raw is None:
        raise ArvanDnsError(_MISSING_KEY_MESSAGE)
    text = str(raw)
    if not text.strip() or _has_control_chars(text):
        raise ArvanDnsError(_MISSING_KEY_MESSAGE)
    tokens = text.split()
    if len(tokens) == 1:
        token = tokens[0]
        if token.lower() == "apikey":
            raise ArvanDnsError(_MISSING_KEY_MESSAGE)
    elif len(tokens) == 2:
        prefix, token = tokens
        if prefix.lower() != "apikey":
            raise ArvanDnsError(_MISSING_KEY_MESSAGE)
    else:
        raise ArvanDnsError(_MISSING_KEY_MESSAGE)
    if not token or _has_control_chars(token):
        raise ArvanDnsError(_MISSING_KEY_MESSAGE)
    return f"Apikey {token}"


def validate_domain(raw: str) -> str:
    """Validate a strict lowercase ASCII DNS zone name."""
    if not isinstance(raw, str):
        raise ArvanDnsError("Invalid Arvan DNS domain")
    text = raw.strip()
    if (
        not text
        or len(text) > 253
        or text != text.lower()
        or "*" in text
        or "/" in text
        or _has_control_chars(raw)
        or any(char.isspace() for char in raw)
        or not _DOMAIN_RE.match(text)
    ):
        raise ArvanDnsError("Invalid Arvan DNS domain")
    return text


def validate_api_base(raw: str) -> str:
    """Validate the Arvan API base URL and strip a trailing slash."""
    if not isinstance(raw, str):
        raise ArvanDnsError("Invalid Arvan DNS API base URL")
    text = raw.strip()
    if not text or _has_control_chars(text) or any(char.isspace() for char in text):
        raise ArvanDnsError("Invalid Arvan DNS API base URL")
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        raise ArvanDnsError("Invalid Arvan DNS API base URL") from None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ArvanDnsError("Invalid Arvan DNS API base URL")
    if parsed.query or parsed.fragment:
        raise ArvanDnsError("Invalid Arvan DNS API base URL")
    return text.rstrip("/")


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a ``KEY=VALUE`` env file, skipping comments and blank lines."""
    values: dict[str, str] = {}
    env_path = Path(path)
    if not env_path.exists():
        return values
    if env_path.is_symlink() or not env_path.is_file():
        raise ArvanDnsError("Invalid Arvan DNS env file")
    try:
        raw_lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise ArvanDnsError("Unable to read Arvan DNS env file") from None
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def _setting(file_values: dict[str, str], name: str, default: str) -> str:
    env_value = os.environ.get(name, "").strip()
    if env_value:
        return env_value
    file_value = file_values.get(name, "").strip()
    if file_value:
        return file_value
    return default


def load_config(args: argparse.Namespace) -> ArvanDnsConfig:
    env_values = parse_env_file(Path(args.env_file))
    api_key = _setting(env_values, "ARVAN_DNS_API_KEY", "")
    domain = args.domain or _setting(env_values, "ARVAN_DNS_DOMAIN", DEFAULT_DOMAIN)
    api_base = _setting(env_values, "ARVAN_DNS_API_BASE", DEFAULT_API_BASE)
    return ArvanDnsConfig(
        api_key=api_key,
        domain=validate_domain(domain),
        api_base=validate_api_base(api_base),
    )


def normalize_record_name(raw_name: object, domain: str) -> str:
    """Normalize an Arvan record name into ``@``, ``*`` or a relative label."""
    text = "" if raw_name is None else str(raw_name)
    text = text.strip().lower().rstrip(".")
    if text in {"", "@", domain}:
        return "@"
    if text == f"*.{domain}":
        return "*"
    if text.endswith("." + domain):
        prefix = text[: -(len(domain) + 1)]
        if prefix == "*":
            return "*"
        if prefix:
            return prefix
    return text


def record_ip_values(value: object) -> list[str]:
    """Return the IPv4/IPv6 strings from an Arvan ``value`` payload."""
    ips: list[str] = []
    if isinstance(value, list):
        for item in value:
            ip = item.get("ip") if isinstance(item, dict) else item
            if isinstance(ip, str) and ip.strip():
                ips.append(ip.strip())
    elif isinstance(value, dict):
        ip = value.get("ip")
        if isinstance(ip, str) and ip.strip():
            ips.append(ip.strip())
    elif isinstance(value, str) and value.strip():
        ips.append(value.strip())
    return ips


def record_text_value(value: object) -> str:
    """Return the TXT text from an Arvan ``value`` payload."""
    if isinstance(value, dict):
        text = value.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(value, str):
        return value
    return ""


def _as_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def sanitize_record(record: dict, domain: str) -> dict:
    record_type = str(record.get("type", "")).strip().lower()
    if record_type in {"a", "aaaa"}:
        value: object = record_ip_values(record.get("value"))
    elif record_type == "txt":
        value = {"text": record_text_value(record.get("value"))}
    else:
        raw_value = record.get("value")
        value = (
            raw_value
            if isinstance(raw_value, (str, int, float, bool, list, dict))
            else str(raw_value)
        )
    return {
        "id": str(record.get("id", "")),
        "type": record_type,
        "name": normalize_record_name(record.get("name"), domain),
        "cloud": bool(record.get("cloud", False)),
        "ttl": _as_int(record.get("ttl")),
        "value": value,
    }


def _extract_record_list(decoded: object) -> list[dict]:
    data: object = decoded
    if isinstance(decoded, dict):
        data = decoded.get("data", decoded.get("records", []))
        if isinstance(data, dict):
            data = data.get("records", [])
    if not isinstance(data, list):
        raise ArvanDnsError("Arvan DNS API returned an unexpected record list")
    return [item for item in data if isinstance(item, dict)]


def _extract_record(decoded: object) -> dict:
    if isinstance(decoded, dict):
        data = decoded.get("data", decoded)
        if isinstance(data, dict):
            record = data.get("record", data)
            if isinstance(record, dict):
                return record
    raise ArvanDnsError("Arvan DNS API returned an unexpected record payload")


def _record_id(record: dict) -> str:
    value = record.get("id")
    if value is None or str(value).strip() == "":
        raise ArvanDnsError("Arvan DNS API record is missing an id")
    return str(value).strip()


class ArvanDnsClient:
    """Minimal ArvanCloud DNS API client with sanitized failures."""

    def __init__(
        self,
        api_key: str,
        api_base: str = DEFAULT_API_BASE,
        timeout: int = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._authorization = normalize_arvan_auth_header(api_key)
        self.api_base = validate_api_base(api_base)
        self.timeout = timeout

    def _records_path(self, domain: str) -> str:
        quoted = urllib.parse.quote(validate_domain(domain), safe="")
        return f"/domains/{quoted}/dns-records"

    def _request(self, method: str, path: str, payload: dict | None = None) -> object:
        url = f"{self.api_base}{path}"
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        headers = {
            "Authorization": self._authorization,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            raise ArvanDnsError(
                f"Arvan DNS API returned HTTP {status} for {method} {path}",
                status_code=status,
            ) from None
        except urllib.error.URLError:
            raise ArvanDnsError(
                f"Arvan DNS API network error for {method} {path}"
            ) from None
        except (OSError, ValueError):
            raise ArvanDnsError(
                f"Arvan DNS API request failed for {method} {path}"
            ) from None
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ArvanDnsError(
                f"Arvan DNS API returned invalid JSON for {method} {path}"
            ) from None

    def list_records(self, domain: str) -> list[dict]:
        return _extract_record_list(self._request("GET", self._records_path(domain)))

    def create_record(self, domain: str, payload: dict) -> dict:
        return _extract_record(self._request("POST", self._records_path(domain), payload))

    def update_record(self, domain: str, record_id: str, payload: dict) -> dict:
        path = f"{self._records_path(domain)}/{urllib.parse.quote(str(record_id), safe='')}"
        return _extract_record(self._request("PUT", path, payload))

    def delete_record(self, domain: str, record_id: str) -> None:
        path = f"{self._records_path(domain)}/{urllib.parse.quote(str(record_id), safe='')}"
        self._request("DELETE", path)


def _parse_ttl(raw: object) -> int:
    try:
        ttl = int(str(raw), 10)
    except (TypeError, ValueError):
        raise ArvanDnsError("Invalid --ttl value; expected an integer") from None
    if ttl < RECORD_TTL_MIN or ttl > RECORD_TTL_MAX:
        raise ArvanDnsError(
            f"--ttl must be between {RECORD_TTL_MIN} and {RECORD_TTL_MAX}"
        )
    return ttl


def parse_a_names(raw: object) -> list[str]:
    if raw is None:
        raw = "@,*"
    names: list[str] = []
    for token in str(raw).split(","):
        name = token.strip()
        if (
            not name
            or _has_control_chars(name)
            or any(char.isspace() for char in name)
            or len(name) > 63
        ):
            raise ArvanDnsError("Invalid --names entry")
        if name not in {"@", "*"} and not _SUBDOMAIN_LABEL_RE.match(name):
            raise ArvanDnsError("Invalid --names entry")
        names.append(name)
    if not names:
        raise ArvanDnsError("--names requires at least one record name")
    unique: list[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return unique


def cmd_list(args: argparse.Namespace) -> int:
    config = load_config(args)
    client = ArvanDnsClient(config.api_key, config.api_base)
    records = client.list_records(config.domain)
    payload = [sanitize_record(record, config.domain) for record in records]
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_ensure_a(args: argparse.Namespace) -> int:
    config = load_config(args)
    try:
        ip = ipaddress.IPv4Address(str(args.ip).strip())
    except (ipaddress.AddressValueError, ValueError):
        raise ArvanDnsError("Invalid --ip value; expected an IPv4 address") from None
    ttl = _parse_ttl(args.ttl)
    names = parse_a_names(args.names)
    dry_run = bool(getattr(args, "dry_run", False))
    client = ArvanDnsClient(config.api_key, config.api_base)
    records = client.list_records(config.domain)
    ip_text = str(ip)
    results: list[dict] = []
    for name in names:
        payload = {
            "type": "a",
            "name": name,
            "value": [{"ip": ip_text}],
            "ttl": ttl,
            "cloud": False,
        }
        matching = [
            record
            for record in records
            if str(record.get("type", "")).strip().lower() == "a"
            and normalize_record_name(record.get("name"), config.domain) == name
        ]
        if not matching:
            entry = {"name": name, "action": "create", "record_id": None, "planned": True}
            if not dry_run:
                created = client.create_record(config.domain, payload)
                entry["record_id"] = _record_id(created)
                entry["planned"] = False
            results.append(entry)
            continue
        first = matching[0]
        first_id = _record_id(first)
        duplicates = matching[1:]
        first_ips = record_ip_values(first.get("value"))
        first_cloud = bool(first.get("cloud"))
        first_ttl = _as_int(first.get("ttl"))
        if (
            not duplicates
            and first_ips == [ip_text]
            and first_cloud is False
            and first_ttl == ttl
        ):
            results.append({"name": name, "action": "unchanged", "record_id": first_id})
            continue
        entry = {
            "name": name,
            "action": "update",
            "record_id": first_id,
            "planned": dry_run,
            "duplicates_removed": 0,
            "duplicate_record_ids": [],
        }
        if not dry_run:
            client.update_record(config.domain, first_id, payload)
        duplicate_ids: list[str] = []
        for duplicate in duplicates:
            duplicate_id = _record_id(duplicate)
            duplicate_ids.append(duplicate_id)
            if not dry_run:
                client.delete_record(config.domain, duplicate_id)
        entry["duplicates_removed"] = len(duplicate_ids)
        entry["duplicate_record_ids"] = duplicate_ids
        results.append(entry)
    summary = {
        "domain": config.domain,
        "ip": ip_text,
        "cloud": False,
        "ttl": ttl,
        "dry_run": dry_run,
        "results": results,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _resolve_certbot_inputs(args: argparse.Namespace) -> tuple[str, str]:
    raw_domain = getattr(args, "certbot_domain", None)
    if raw_domain is None:
        raw_domain = os.environ.get("CERTBOT_DOMAIN", "")
    certbot_domain = (raw_domain or "").strip().lower().rstrip(".")
    raw_validation = getattr(args, "certbot_validation", None)
    if raw_validation is None:
        raw_validation = os.environ.get("CERTBOT_VALIDATION", "")
    validation = (raw_validation or "").strip()
    if not certbot_domain:
        raise ArvanDnsError("CERTBOT_DOMAIN is required")
    if (
        not validation
        or _has_control_chars(validation)
        or any(char.isspace() for char in validation)
        or not _ACME_VALIDATION_RE.match(validation)
    ):
        raise ArvanDnsError(
            "CERTBOT_VALIDATION is missing or contains unsupported characters"
        )
    return certbot_domain, validation


def certbot_record_name(certbot_domain: str, base_domain: str) -> str:
    """Map a Certbot identifier to its Arvan TXT record name (fail closed)."""
    if certbot_domain == base_domain:
        return "_acme-challenge"
    # ACME DNS-01 wildcard challenges are published on the apex record name.
    if certbot_domain == f"*.{base_domain}":
        return "_acme-challenge"
    suffix = "." + base_domain
    if not certbot_domain.endswith(suffix):
        raise ArvanDnsError("CERTBOT_DOMAIN is outside the configured Arvan DNS domain")
    prefix = certbot_domain[: -len(suffix)]
    if (
        not prefix
        or "*" in prefix
        or _has_control_chars(prefix)
        or any(char.isspace() for char in prefix)
        or len(prefix) > 63
        or not _SUBDOMAIN_LABEL_RE.match(prefix)
    ):
        raise ArvanDnsError("CERTBOT_DOMAIN is outside the configured Arvan DNS domain")
    return f"_acme-challenge.{prefix}"


def _prepare_state_dir(raw: object) -> Path:
    path = Path(str(raw or DEFAULT_STATE_DIR))
    if path.is_symlink():
        raise ArvanDnsError("Certbot state directory must not be a symlink")
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
    except OSError:
        raise ArvanDnsError("Unable to prepare Certbot state directory") from None
    if not path.is_dir():
        raise ArvanDnsError("Unable to prepare Certbot state directory")
    return path


def _acquire_state_lock(state_dir: Path) -> int:
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(state_dir / ".lock"), flags, 0o600)
    except OSError:
        raise ArvanDnsError("Unable to open Certbot state lock") from None
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        os.close(fd)
        raise ArvanDnsError("Unable to lock Certbot state directory") from None
    return fd


def _release_state_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


def _read_state(state_path: Path) -> list[dict]:
    try:
        raw = state_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError:
        raise ArvanDnsError("Unable to read the Certbot state file") from None
    if not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        raise ArvanDnsError("The Certbot state file is corrupt") from None
    if not isinstance(payload, list):
        raise ArvanDnsError("The Certbot state file is corrupt")
    entries: list[dict] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ArvanDnsError("The Certbot state file is corrupt")
        entries.append(item)
    return entries


def _write_state(state_path: Path, entries: list[dict]) -> None:
    tmp_path = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
    payload = json.dumps(entries, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(tmp_path), flags, 0o600)
    except OSError:
        raise ArvanDnsError("Unable to write the Certbot state file") from None
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise ArvanDnsError("Unable to write the Certbot state file") from None
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise ArvanDnsError("Unable to write the Certbot state file") from None
    try:
        os.replace(str(tmp_path), str(state_path))
        dir_fd = os.open(str(state_path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise ArvanDnsError("Unable to persist the Certbot state file") from None


def _state_entry_matches(
    entry: dict, domain: str, record_name: str, validation: str
) -> bool:
    return (
        str(entry.get("domain", "")) == domain
        and str(entry.get("name", "")) == record_name
        and str(entry.get("validation", "")) == validation
    )


def _propagation_seconds(raw: object) -> int:
    try:
        seconds = int(str(raw), 10)
    except (TypeError, ValueError):
        raise ArvanDnsError(
            "Invalid --propagation-seconds value; expected an integer"
        ) from None
    if seconds < 0 or seconds > MAX_PROPAGATION_SECONDS:
        raise ArvanDnsError(
            f"--propagation-seconds must be between 0 and {MAX_PROPAGATION_SECONDS}"
        )
    return seconds


def cmd_certbot_auth(args: argparse.Namespace) -> int:
    config = load_config(args)
    certbot_domain, validation = _resolve_certbot_inputs(args)
    record_name = certbot_record_name(certbot_domain, config.domain)
    propagation_seconds = _propagation_seconds(
        getattr(args, "propagation_seconds", DEFAULT_PROPAGATION_SECONDS)
    )
    no_wait = bool(getattr(args, "no_wait", False))
    client = ArvanDnsClient(config.api_key, config.api_base)
    payload = {
        "type": "txt",
        "name": record_name,
        "value": {"text": validation},
        "ttl": ACME_RECORD_TTL,
        "cloud": False,
    }
    created = client.create_record(config.domain, payload)
    record_id = _record_id(created)
    state_dir = _prepare_state_dir(getattr(args, "state_dir", DEFAULT_STATE_DIR))
    lock_fd = _acquire_state_lock(state_dir)
    try:
        state_path = state_dir / "state.json"
        entries = _read_state(state_path)
        entries.append(
            {
                "domain": config.domain,
                "name": record_name,
                "validation": validation,
                "record_id": record_id,
                "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
        )
        _write_state(state_path, entries)
    finally:
        _release_state_lock(lock_fd)
    if not no_wait and propagation_seconds > 0:
        time.sleep(propagation_seconds)
    print(
        json.dumps(
            {
                "domain": config.domain,
                "name": record_name,
                "record_id": record_id,
                "propagation_seconds": 0 if no_wait else propagation_seconds,
            },
            sort_keys=True,
        )
    )
    return 0


def cmd_certbot_cleanup(args: argparse.Namespace) -> int:
    config = load_config(args)
    certbot_domain, validation = _resolve_certbot_inputs(args)
    record_name = certbot_record_name(certbot_domain, config.domain)
    client = ArvanDnsClient(config.api_key, config.api_base)
    state_dir = _prepare_state_dir(getattr(args, "state_dir", DEFAULT_STATE_DIR))
    state_path = state_dir / "state.json"
    removed: list[str] = []
    failure: ArvanDnsError | None = None
    lock_fd = _acquire_state_lock(state_dir)
    try:
        state_existed = state_path.exists()
        entries = _read_state(state_path)
        remaining: list[dict] = []
        matched_count = 0
        for entry in entries:
            if not _state_entry_matches(entry, config.domain, record_name, validation):
                remaining.append(entry)
                continue
            matched_count += 1
            record_id = str(entry.get("record_id", "")).strip()
            if not record_id:
                continue
            deleted = False
            try:
                client.delete_record(config.domain, record_id)
                deleted = True
            except ArvanDnsError as exc:
                if exc.status_code == 404:
                    pass
                else:
                    remaining.append(entry)
                    failure = failure or exc
                    continue
            if deleted:
                removed.append(record_id)
        if state_existed or matched_count:
            _write_state(state_path, remaining)
        if matched_count == 0:
            for record in client.list_records(config.domain):
                if str(record.get("type", "")).strip().lower() != "txt":
                    continue
                if normalize_record_name(record.get("name"), config.domain) != record_name:
                    continue
                if record_text_value(record.get("value")) != validation:
                    continue
                record_id = _record_id(record)
                try:
                    client.delete_record(config.domain, record_id)
                except ArvanDnsError as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                removed.append(record_id)
    finally:
        _release_state_lock(lock_fd)
    if failure is not None:
        raise failure
    print(
        json.dumps(
            {
                "domain": config.domain,
                "name": record_name,
                "removed_record_ids": removed,
            },
            sort_keys=True,
        )
    )
    return 0


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--env-file",
        default=os.getenv("ARVAN_DNS_ENV_FILE", DEFAULT_ENV_FILE),
        help="Root-owned KEY=VALUE env file with the Arvan DNS credentials.",
    )
    parser.add_argument(
        "--domain",
        default=None,
        help=f"Arvan DNS zone (default {DEFAULT_DOMAIN} or $ARVAN_DNS_DOMAIN).",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="arvan_dns.py",
        description="ArvanCloud DNS-Only record management and Certbot hooks.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser(
        "list", help="Print a sanitized JSON view of zone records."
    )
    _add_common_arguments(list_parser)
    list_parser.set_defaults(handler=cmd_list)

    ensure_parser = subparsers.add_parser(
        "ensure-a", help="Create/update DNS-Only A records (cloud=false)."
    )
    _add_common_arguments(ensure_parser)
    ensure_parser.add_argument("--ip", required=True, help="IPv4 address to publish.")
    ensure_parser.add_argument(
        "--names", default="@,*", help="Comma separated record names (default @,*)."
    )
    ensure_parser.add_argument("--ttl", default="120", help="Record TTL (120-86400).")
    ensure_parser.add_argument(
        "--dry-run", action="store_true", help="Report planned actions without mutating."
    )
    ensure_parser.set_defaults(handler=cmd_ensure_a)

    auth_parser = subparsers.add_parser(
        "certbot-auth", help="Create the Certbot DNS-01 TXT challenge record."
    )
    _add_common_arguments(auth_parser)
    auth_parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    auth_parser.add_argument(
        "--propagation-seconds", default=str(DEFAULT_PROPAGATION_SECONDS)
    )
    auth_parser.add_argument("--no-wait", action="store_true")
    auth_parser.add_argument("--certbot-domain", default=None)
    auth_parser.add_argument("--certbot-validation", default=None)
    auth_parser.set_defaults(handler=cmd_certbot_auth)

    cleanup_parser = subparsers.add_parser(
        "certbot-cleanup", help="Delete the Certbot DNS-01 TXT challenge record."
    )
    _add_common_arguments(cleanup_parser)
    cleanup_parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    cleanup_parser.add_argument("--certbot-domain", default=None)
    cleanup_parser.add_argument("--certbot-validation", default=None)
    cleanup_parser.set_defaults(handler=cmd_certbot_cleanup)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        return handler(args)
    except ArvanDnsError as exc:
        print(f"arvan_dns: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("arvan_dns: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

