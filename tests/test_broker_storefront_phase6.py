"""Phase 6 Stage A: Arvan DNS-Only hooks, storefront Nginx templates, packaging.

These tests are hermetic: every ArvanCloud HTTP call is served by an in-process
fake, and no live DNS, nginx, certbot, or secret path is touched.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
PHASE6_ARVAN_SCRIPTS = ("scripts/arvan_dns.py", "scripts/render_storefront_nginx.py")
TEST_API_KEY = "3f2a7c9e-0b1d-4c5f-8a6b-7d8e9f0a1b2c"
FORBIDDEN_IDENTITIES = (
    "65.109.214.203",
    "65.109.216.187",
    "65.109.220.59",
    "95.38.164.29",
    "coin.gold-trade.ir",
    "coin.362514.ir",
    "fi.362514.ir",
)


def _load_module(name: str, relative_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


arvan_dns = _load_module("arvan_dns_phase6", "scripts/arvan_dns.py")
render_nginx = _load_module("render_storefront_nginx_phase6", "scripts/render_storefront_nginx.py")


class FakeResponse:
    def __init__(self, payload):
        self._body = b"" if payload is None else json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class FakeArvanApi:
    """Records every request and serves a mutable in-memory DNS zone."""

    def __init__(self, records=None):
        self.records = [dict(record) for record in (records or [])]
        self.requests = []
        self._next_id = 100

    def __call__(self, request, timeout=None):
        method = request.get_method()
        url = request.full_url
        path = urllib.parse.urlsplit(url).path
        body = json.loads(request.data.decode("utf-8")) if request.data else None
        self.requests.append(
            {
                "method": method,
                "url": url,
                "path": path,
                "body": body,
                "headers": {key.lower(): value for key, value in request.header_items()},
            }
        )
        if method == "GET":
            return FakeResponse({"data": [dict(record) for record in self.records]})
        if method == "POST":
            self._next_id += 1
            record = dict(body or {})
            record.setdefault("cloud", False)
            record["id"] = f"rec-{self._next_id}"
            self.records.append(record)
            return FakeResponse({"data": dict(record)})
        record_id = urllib.parse.unquote(path.rstrip("/").rsplit("/", 1)[-1])
        existing = next(
            (record for record in self.records if str(record.get("id")) == record_id),
            None,
        )
        if existing is None:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        if method == "PUT":
            existing.update(body or {})
            return FakeResponse({"data": dict(existing)})
        if method == "DELETE":
            self.records.remove(existing)
            return FakeResponse({"data": {}})
        raise AssertionError(f"unexpected method {method}")

    def mutation_requests(self):
        return [request for request in self.requests if request["method"] != "GET"]

    def records_of_type(self, record_type):
        return [
            record
            for record in self.records
            if str(record.get("type", "")).lower() == record_type
        ]


def write_env_file(directory, *, api_key=TEST_API_KEY, domain="talahub.net", api_base=None):
    api_base = api_base or "https://dns-api.invalid/cdn/4.0"
    path = Path(directory) / "arvan_dns.env"
    path.write_text(
        "\n".join(
            [
                "# Phase 6 hermetic test credentials",
                f"ARVAN_DNS_API_KEY='{api_key}'",
                f"ARVAN_DNS_DOMAIN={domain}",
                f'ARVAN_DNS_API_BASE="{api_base}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def run_cli(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = arvan_dns.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def split_function(source: str, name: str) -> str:
    marker = name + "() {"
    return marker + source.split(marker, 1)[1].split("\n}\n", 1)[0] + "\n}\n"


class ArvanDnsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = Path(self._tmp.name)
        self.env_file = write_env_file(self.tmpdir)

    def start_api(self, records=None):
        api = FakeArvanApi(records)
        patcher = patch.object(arvan_dns.urllib.request, "urlopen", side_effect=api)
        patcher.start()
        self.addCleanup(patcher.stop)
        return api

    def cli(self, subcommand, *extra):
        return run_cli([subcommand, "--env-file", str(self.env_file), *extra])


class AuthHeaderNormalizationTests(unittest.TestCase):
    def test_accepts_raw_key_and_apikey_prefix_variants(self):
        for raw in (
            TEST_API_KEY,
            f"Apikey {TEST_API_KEY}",
            f"apikey {TEST_API_KEY}",
            f"  APIKEY   {TEST_API_KEY}  ",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    arvan_dns.normalize_arvan_auth_header(raw),
                    f"Apikey {TEST_API_KEY}",
                )

    def test_rejects_empty_control_characters_and_extra_tokens_without_leaking(self):
        for raw in (
            None,
            "",
            "   ",
            "\n",
            f"{TEST_API_KEY}\r\n",
            f"{TEST_API_KEY}\x00",
            f"{TEST_API_KEY} extra tokens",
            f"Bearer {TEST_API_KEY}",
            "Apikey",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(arvan_dns.ArvanDnsError) as ctx:
                    arvan_dns.normalize_arvan_auth_header(raw)
                message = str(ctx.exception)
                self.assertEqual(message, "Missing or invalid Arvan DNS API key")
                self.assertNotIn(TEST_API_KEY, message)

    def test_environment_values_override_env_file_and_validate_domain(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = write_env_file(tmpdir, api_key="file-key")
            args = arvan_dns.build_parser().parse_args(
                ["list", "--env-file", str(env_file), "--domain", "talahub.net"]
            )
            with patch.dict(
                os.environ,
                {
                    "ARVAN_DNS_API_KEY": "env-key",
                    "ARVAN_DNS_API_BASE": "https://env.invalid/base",
                },
            ):
                config = arvan_dns.load_config(args)
            self.assertEqual(config.api_key, "env-key")
            self.assertEqual(config.api_base, "https://env.invalid/base")
            self.assertEqual(config.domain, "talahub.net")

    def test_domain_validation_rejects_wildcards_slashes_and_control_chars(self):
        for value in ("", "talahub", "*.talahub.net", "talahub.net/evil", "talahub.net\n", "TALAHUB.NET"):
            with self.subTest(value=value):
                with self.assertRaises(arvan_dns.ArvanDnsError):
                    arvan_dns.validate_domain(value)



class EnsureARecordTests(ArvanDnsTestCase):
    def test_creates_apex_and_wildcard_dns_only_records(self):
        api = self.start_api([])
        code, stdout, stderr = self.cli(
            "ensure-a", "--ip", "203.0.113.10", "--ttl", "120", "--names", "@,*"
        )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        summary = json.loads(stdout)
        self.assertEqual(summary["domain"], "talahub.net")
        self.assertEqual(summary["ip"], "203.0.113.10")
        self.assertIs(summary["cloud"], False)
        self.assertEqual(summary["ttl"], 120)
        self.assertIs(summary["dry_run"], False)
        self.assertEqual([entry["action"] for entry in summary["results"]], ["create", "create"])
        self.assertEqual([entry["name"] for entry in summary["results"]], ["@", "*"])

        posts = [request for request in api.requests if request["method"] == "POST"]
        self.assertEqual(len(posts), 2)
        for post in posts:
            self.assertEqual(
                post["body"],
                {
                    "type": "a",
                    "name": post["body"]["name"],
                    "value": [{"ip": "203.0.113.10"}],
                    "ttl": 120,
                    "cloud": False,
                },
            )
            self.assertIs(post["body"]["cloud"], False)
            self.assertEqual(post["headers"]["authorization"], f"Apikey {TEST_API_KEY}")
            self.assertEqual(post["headers"]["user-agent"], "trading-bot-arvan-dns/1.0")
        self.assertEqual({post["body"]["name"] for post in posts}, {"@", "*"})
        self.assertNotIn(TEST_API_KEY, stdout + stderr)

    def test_unchanged_records_are_idempotent_and_skip_all_mutations(self):
        api = self.start_api(
            [
                {
                    "id": "a-apex",
                    "type": "A",
                    "name": "talahub.net.",
                    "value": [{"ip": "203.0.113.10"}],
                    "ttl": 120,
                    "cloud": False,
                },
                {
                    "id": "a-wildcard",
                    "type": "a",
                    "name": "*.talahub.net",
                    "value": {"ip": "203.0.113.10"},
                    "ttl": 120,
                    "cloud": False,
                },
            ]
        )
        code, stdout, stderr = self.cli("ensure-a", "--ip", "203.0.113.10")
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        self.assertEqual(
            [entry["action"] for entry in summary["results"]], ["unchanged", "unchanged"]
        )
        self.assertEqual(summary["results"][0]["record_id"], "a-apex")
        self.assertEqual(api.mutation_requests(), [])

    def test_updates_mismatched_record_and_deletes_duplicates(self):
        api = self.start_api(
            [
                {
                    "id": "a-apex-primary",
                    "type": "a",
                    "name": "@",
                    "value": [{"ip": "198.51.100.7"}],
                    "ttl": 300,
                    "cloud": True,
                },
                {
                    "id": "a-apex-duplicate",
                    "type": "a",
                    "name": "talahub.net",
                    "value": [{"ip": "198.51.100.7"}],
                    "ttl": 300,
                    "cloud": False,
                },
                {
                    "id": "a-wildcard-ok",
                    "type": "a",
                    "name": "*",
                    "value": [{"ip": "203.0.113.10"}],
                    "ttl": 120,
                    "cloud": False,
                },
            ]
        )
        code, stdout, stderr = self.cli("ensure-a", "--ip", "203.0.113.10")
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        by_name = {entry["name"]: entry for entry in summary["results"]}
        self.assertEqual(by_name["@"]["action"], "update")
        self.assertEqual(by_name["@"]["record_id"], "a-apex-primary")
        self.assertEqual(by_name["@"]["duplicates_removed"], 1)
        self.assertEqual(by_name["@"]["duplicate_record_ids"], ["a-apex-duplicate"])
        self.assertEqual(by_name["*"]["action"], "unchanged")

        mutations = api.mutation_requests()
        self.assertEqual([request["method"] for request in mutations], ["PUT", "DELETE"])
        self.assertTrue(mutations[0]["url"].endswith("/a-apex-primary"))
        self.assertTrue(mutations[1]["url"].endswith("/a-apex-duplicate"))
        self.assertIs(mutations[0]["body"]["cloud"], False)
        updated = next(record for record in api.records if record["id"] == "a-apex-primary")
        self.assertEqual(updated["value"], [{"ip": "203.0.113.10"}])
        self.assertEqual(updated["ttl"], 120)
        self.assertIs(updated["cloud"], False)


    def test_dry_run_reports_plans_without_any_mutation(self):
        api = self.start_api(
            [
                {
                    "id": "a-apex-stale",
                    "type": "a",
                    "name": "@",
                    "value": [{"ip": "198.51.100.7"}],
                    "ttl": 300,
                    "cloud": True,
                }
            ]
        )
        code, stdout, stderr = self.cli(
            "ensure-a", "--ip", "203.0.113.10", "--names", "@,*", "--dry-run"
        )
        self.assertEqual(code, 0, stderr)
        summary = json.loads(stdout)
        self.assertIs(summary["dry_run"], True)
        self.assertEqual([entry["action"] for entry in summary["results"]], ["update", "create"])
        self.assertIs(summary["results"][0]["planned"], True)
        self.assertIs(summary["results"][1]["planned"], True)
        self.assertEqual(api.mutation_requests(), [])

    def test_rejects_invalid_ipv4_and_ttl_values(self):
        self.start_api([])
        for ip in ("999.1.1.1", "example.com", "", "203.0.113.10/24"):
            with self.subTest(ip=ip):
                code, stdout, stderr = self.cli("ensure-a", "--ip", ip)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("Invalid --ip value", stderr)
        for ttl in ("0", "119", "86401", "not-a-number"):
            with self.subTest(ttl=ttl):
                code, stdout, stderr = self.cli("ensure-a", "--ip", "203.0.113.10", "--ttl", ttl)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("--ttl", stderr)
        for names in (",", "@,", "bad name", "bad/name", "bad\x01name"):
            with self.subTest(names=names):
                code, stdout, stderr = self.cli(
                    "ensure-a", "--ip", "203.0.113.10", "--names", names
                )
                self.assertEqual(code, 1)
                self.assertIn("Invalid --names entry", stderr)



APEX_VALIDATION = "apex-token_abcdefghijklmnop0123456789"
WILD_VALIDATION = "wild-token_zyxwvutsrqponmlk9876543210"


class CertbotHookTests(ArvanDnsTestCase):
    def auth(self, domain, validation, state_dir):
        return run_cli(
            [
                "certbot-auth",
                "--env-file",
                str(self.env_file),
                "--state-dir",
                str(state_dir),
                "--certbot-domain",
                domain,
                "--certbot-validation",
                validation,
                "--no-wait",
            ]
        )

    def cleanup(self, domain, validation, state_dir):
        return run_cli(
            [
                "certbot-cleanup",
                "--env-file",
                str(self.env_file),
                "--state-dir",
                str(state_dir),
                "--certbot-domain",
                domain,
                "--certbot-validation",
                validation,
            ]
        )

    def test_dual_apex_and_wildcard_challenges_preserve_every_record_id(self):
        api = self.start_api([])
        state_dir = self.tmpdir / "certbot-state"
        code, stdout, stderr = self.auth("talahub.net", APEX_VALIDATION, state_dir)
        self.assertEqual(code, 0, stderr)
        apex_result = json.loads(stdout)
        self.assertEqual(apex_result["name"], "_acme-challenge")

        code, stdout, stderr = self.auth("*.talahub.net", WILD_VALIDATION, state_dir)
        self.assertEqual(code, 0, stderr)
        wild_result = json.loads(stdout)
        self.assertEqual(wild_result["name"], "_acme-challenge")
        self.assertNotEqual(apex_result["record_id"], wild_result["record_id"])

        state_path = state_dir / "state.json"
        entries = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(entries), 2)
        self.assertEqual(
            {entry["record_id"] for entry in entries},
            {apex_result["record_id"], wild_result["record_id"]},
        )
        self.assertEqual({entry["domain"] for entry in entries}, {"talahub.net"})
        self.assertEqual({entry["name"] for entry in entries}, {"_acme-challenge"})
        self.assertEqual(
            {entry["validation"] for entry in entries},
            {APEX_VALIDATION, WILD_VALIDATION},
        )
        self.assertTrue(all(entry.get("created_at") for entry in entries))
        self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)

        txt_records = api.records_of_type("txt")
        self.assertEqual(len(txt_records), 2)
        for record in txt_records:
            self.assertEqual(record["name"], "_acme-challenge")
            self.assertEqual(record["ttl"], 120)
            self.assertIs(record["cloud"], False)
            self.assertIn(record["value"]["text"], {APEX_VALIDATION, WILD_VALIDATION})
        self.assertNotIn(TEST_API_KEY, stdout + stderr)

    def test_cleanup_removes_only_the_matching_challenge(self):
        api = self.start_api([])
        state_dir = self.tmpdir / "certbot-state"
        self.assertEqual(self.auth("talahub.net", APEX_VALIDATION, state_dir)[0], 0)
        self.assertEqual(self.auth("*.talahub.net", WILD_VALIDATION, state_dir)[0], 0)
        api.records.append(
            {
                "id": "txt-unrelated",
                "type": "txt",
                "name": "_acme-challenge.www",
                "value": {"text": APEX_VALIDATION},
                "ttl": 120,
                "cloud": False,
            }
        )

        code, stdout, stderr = self.cleanup("talahub.net", APEX_VALIDATION, state_dir)
        self.assertEqual(code, 0, stderr)
        removed = json.loads(stdout)["removed_record_ids"]
        self.assertEqual(len(removed), 1)

        remaining_state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(len(remaining_state), 1)
        self.assertEqual(remaining_state[0]["validation"], WILD_VALIDATION)
        remaining_txt = {record["id"]: record for record in api.records_of_type("txt")}
        self.assertEqual(
            set(remaining_txt),
            {"txt-unrelated", remaining_state[0]["record_id"]},
        )

        code, stdout, stderr = self.cleanup("*.talahub.net", WILD_VALIDATION, state_dir)
        self.assertEqual(code, 0, stderr)
        remaining_txt = [record["id"] for record in api.records_of_type("txt")]
        self.assertEqual(remaining_txt, ["txt-unrelated"])
        self.assertEqual(json.loads((state_dir / "state.json").read_text(encoding="utf-8")), [])


    def test_fallback_cleanup_with_empty_state_only_deletes_matching_name_and_text(self):
        api = self.start_api(
            [
                {
                    "id": "txt-target",
                    "type": "TXT",
                    "name": "_acme-challenge.talahub.net.",
                    "value": {"text": APEX_VALIDATION},
                    "ttl": 120,
                },
                {
                    "id": "txt-other-value",
                    "type": "txt",
                    "name": "_acme-challenge",
                    "value": {"text": WILD_VALIDATION},
                    "ttl": 120,
                },
                {
                    "id": "txt-other-name",
                    "type": "txt",
                    "name": "_acme-challenge.www",
                    "value": {"text": APEX_VALIDATION},
                    "ttl": 120,
                },
                {
                    "id": "a-apex",
                    "type": "a",
                    "name": "@",
                    "value": [{"ip": "203.0.113.10"}],
                    "ttl": 120,
                    "cloud": False,
                },
            ]
        )
        state_dir = self.tmpdir / "fallback-state"
        code, stdout, stderr = self.cleanup("talahub.net", APEX_VALIDATION, state_dir)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["removed_record_ids"], ["txt-target"])
        remaining = {record["id"] for record in api.records}
        self.assertEqual(remaining, {"txt-other-value", "txt-other-name", "a-apex"})
        self.assertFalse((state_dir / "state.json").exists())

    def test_cleanup_treats_missing_record_as_already_removed(self):
        api = self.start_api([])
        state_dir = self.tmpdir / "certbot-state"
        self.assertEqual(self.auth("talahub.net", APEX_VALIDATION, state_dir)[0], 0)
        api.records.clear()
        code, stdout, stderr = self.cleanup("talahub.net", APEX_VALIDATION, state_dir)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["removed_record_ids"], [])
        self.assertEqual(json.loads((state_dir / "state.json").read_text(encoding="utf-8")), [])

    def test_certbot_domain_outside_zone_fails_closed_before_any_mutation(self):
        api = self.start_api([])
        state_dir = self.tmpdir / "certbot-state"
        for domain in ("evil.example.com", "talahub.net.evil.com", "*.evil.com", "*.www.talahub.net"):
            with self.subTest(domain=domain):
                code, stdout, stderr = self.auth(domain, APEX_VALIDATION, state_dir)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("CERTBOT_DOMAIN", stderr)
        self.assertEqual(api.requests, [])
        self.assertFalse((state_dir / "state.json").exists())

    def test_certbot_reads_domain_and_validation_from_environment(self):
        api = self.start_api([])
        state_dir = self.tmpdir / "certbot-state"
        with patch.dict(
            os.environ,
            {"CERTBOT_DOMAIN": "cdn.talahub.net", "CERTBOT_VALIDATION": WILD_VALIDATION},
        ):
            code, stdout, stderr = run_cli(
                [
                    "certbot-auth",
                    "--env-file",
                    str(self.env_file),
                    "--state-dir",
                    str(state_dir),
                    "--no-wait",
                ]
            )
        self.assertEqual(code, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["name"], "_acme-challenge.cdn")
        self.assertEqual(api.records_of_type("txt")[0]["name"], "_acme-challenge.cdn")

    def test_propagation_seconds_validation(self):
        self.start_api([])
        state_dir = self.tmpdir / "certbot-state"
        for value in ("-1", "901", "nope"):
            with self.subTest(value=value):
                code, stdout, stderr = run_cli(
                    [
                        "certbot-auth",
                        "--env-file",
                        str(self.env_file),
                        "--state-dir",
                        str(state_dir),
                        "--certbot-domain",
                        "talahub.net",
                        "--certbot-validation",
                        APEX_VALIDATION,
                        "--propagation-seconds",
                        value,
                    ]
                )
                self.assertEqual(code, 1)
                self.assertIn("--propagation-seconds", stderr)



class ListAndSecretSafetyTests(ArvanDnsTestCase):
    def test_list_prints_sanitized_records_only(self):
        api = self.start_api(
            [
                {
                    "id": "a-apex",
                    "type": "A",
                    "name": "talahub.net",
                    "value": [{"ip": "203.0.113.10"}, {"ip": "203.0.113.11"}],
                    "ttl": 120,
                    "cloud": False,
                },
                {
                    "id": "mx-apex",
                    "type": "MX",
                    "name": "@",
                    "value": "mail.talahub.net",
                    "ttl": 3600,
                    "cloud": True,
                },
            ]
        )
        code, stdout, stderr = self.cli("list")
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(len(payload), 2)
        for item in payload:
            self.assertEqual(set(item), {"id", "type", "name", "cloud", "ttl", "value"})
        self.assertEqual(payload[0]["name"], "@")
        self.assertEqual(payload[0]["value"], ["203.0.113.10", "203.0.113.11"])
        self.assertEqual(payload[1]["name"], "@")
        self.assertEqual(payload[1]["value"], "mail.talahub.net")
        self.assertEqual(api.requests[0]["headers"]["authorization"], f"Apikey {TEST_API_KEY}")
        self.assertNotIn(TEST_API_KEY, stdout + stderr)
        self.assertNotIn("Apikey", stdout + stderr)

    def test_cli_errors_never_leak_the_api_key(self):
        for error in (
            urllib.error.HTTPError("https://dns-api.invalid/x", 401, "unauthorized", {}, None),
            urllib.error.URLError("unreachable"),
            ValueError("bad payload"),
        ):
            with self.subTest(error=type(error).__name__):
                with patch.object(arvan_dns.urllib.request, "urlopen", side_effect=error):
                    code, stdout, stderr = self.cli("list")
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertNotIn(TEST_API_KEY, stderr)
                self.assertNotIn("Apikey", stderr)
                self.assertIn("arvan_dns:", stderr)



class RenderStorefrontNginxTests(unittest.TestCase):
    def test_finland_render_matches_proxy_protocol_topology(self):
        rendered = render_nginx.render_config("finland", domain="talahub.net")
        self.assertNotIn("__", rendered)
        self.assertIn("listen 80;", rendered)
        self.assertIn("listen [::]:80;", rendered)
        self.assertIn("server_name talahub.net *.talahub.net;", rendered)
        self.assertIn("return 301 https://$host$request_uri;", rendered)
        self.assertIn("listen 127.0.0.1:8443 ssl proxy_protocol;", rendered)
        self.assertIn("http2 on;", rendered)
        self.assertIn("set_real_ip_from 127.0.0.1;", rendered)
        self.assertIn("real_ip_header proxy_protocol;", rendered)
        self.assertIn("client_max_body_size 12M;", rendered)
        self.assertIn("server_tokens off;", rendered)
        self.assertIn("root /srv/trading-bot/app/storefront_dist;", rendered)
        self.assertIn(
            "ssl_certificate /etc/letsencrypt/live/talahub.net/fullchain.pem;", rendered
        )
        self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", rendered)
        self.assertIn('add_header X-Frame-Options "SAMEORIGIN" always;', rendered)
        self.assertIn('add_header X-Content-Type-Options "nosniff" always;', rendered)
        self.assertIn('add_header Referrer-Policy "no-referrer" always;', rendered)
        self.assertIn("proxy_set_header X-Forwarded-Proto https;", rendered)
        self.assertNotIn("X-Forwarded-Proto $scheme;", rendered)
        self.assertNotIn("try_files $uri $uri/ /index.html", rendered)
        self.assertNotIn("try_files /index.html", rendered)

    def test_iran_render_terminates_tls_locally_on_443(self):
        rendered = render_nginx.render_config("iran", domain="talahub.net")
        self.assertNotIn("__", rendered)
        self.assertIn("listen 443 ssl;", rendered)
        self.assertIn("listen [::]:443 ssl;", rendered)
        self.assertNotIn("proxy_protocol", rendered)
        self.assertNotIn("set_real_ip_from", rendered)
        self.assertIn("proxy_set_header X-Forwarded-Proto $scheme;", rendered)
        self.assertIn("proxy_pass http://trading_bot_api;", rendered)
        self.assertNotIn("upstream trading_bot_api", rendered)
        self.assertNotIn("try_files $uri $uri/ /index.html", rendered)

    def test_both_modes_keep_storefront_routing_and_edge_isolation(self):
        for mode in ("finland", "iran"):
            with self.subTest(mode=mode):
                rendered = render_nginx.render_config(mode, domain="shop.example.com")
                self.assertIn("location = /metrics {", rendered)
                self.assertIn("location /uploads/ {", rendered)
                ws_block = rendered.split(
                    "location = /api/storefront/realtime/ws {", 1
                )[1].split("}", 1)[0]
                self.assertIn("proxy_http_version 1.1;", ws_block)
                self.assertIn("proxy_set_header Upgrade $http_upgrade;", ws_block)
                self.assertIn('proxy_set_header Connection "upgrade";', ws_block)
                self.assertIn("proxy_set_header Host $host;", ws_block)
                self.assertIn("proxy_buffering off;", ws_block)
                self.assertIn("proxy_read_timeout 7d;", ws_block)
                api_block = rendered.split("location ^~ /api/storefront/ {", 1)[1].split("}", 1)[0]
                self.assertIn("proxy_pass http://trading_bot_api;", api_block)
                self.assertIn("proxy_http_version 1.1;", api_block)
                self.assertIn('proxy_set_header Connection "";', api_block)
                isolation = rendered.split("location ^~ /api/ {", 1)[1].split("}", 1)[0]
                self.assertIn("return 404;", isolation)
                manifest_block = rendered.split(
                    "location = /manifest.webmanifest {", 1
                )[1].split("}", 1)[0]
                self.assertIn("proxy_pass http://trading_bot_api;", manifest_block)
                self.assertIn("proxy_set_header Host $host;", manifest_block)
                root_block = rendered.split("    location / {", 1)[1]
                self.assertIn("proxy_pass http://trading_bot_api;", root_block)
                self.assertIn("location @storefront_stale_js_chunk {", rendered)
                self.assertIn("return 410;", rendered)
                self.assertIn("pwa-[^/]+\\.png", rendered)
                self.assertIn("location = /sw.js {", rendered)
                sw_block = rendered.split("location = /sw.js {", 1)[1].split("}", 1)[0]
                self.assertIn("try_files $uri =404;", sw_block)
                self.assertIn("default_type application/javascript;", sw_block)
                self.assertIn(
                    'add_header Cache-Control "no-cache, must-revalidate" always;',
                    sw_block,
                )
                self.assertIn('add_header Service-Worker-Allowed "/" always;', sw_block)
                self.assertIn('add_header X-Static-Delivery "nginx" always;', sw_block)
                self.assertIn(
                    'add_header X-Content-Type-Options "nosniff" always;', sw_block
                )
                for marker in (
                    "location ~ ^/assets/.*\\.js$ {",
                    "location /assets/ {",
                    "location ~* ^/(pwa-[^/]+\\.png|favicon\\.svg|favicon\\.ico)$ {",
                    "location @storefront_stale_js_chunk {",
                ):
                    block = rendered.split(marker, 1)[1].split("}", 1)[0]
                    self.assertIn('add_header X-Content-Type-Options "nosniff" always;', block)

    def test_rejects_unsafe_domain_path_and_upstream_values(self):
        unsafe_values = {
            "domain": ("bad;domain", "bad{domain", "*.example.com", "UPPER.example.com", "bad domain", "bad\nexample.com"),
            "root": ("/srv/x;y", "/srv/{x}", "/srv/'x'", "/srv/x y", "/srv/x\n", "/srv/$x", "relative/path"),
            "ssl_dir": ("/etc/letsencrypt/live/x;rm", "/etc/letsencrypt/live/x}"),
            "upstream": ("bad;upstream", "bad upstream", "bad{upstream", 'bad"upstream'),
        }
        for option, values in unsafe_values.items():
            for value in values:
                with self.subTest(option=option, value=value):
                    kwargs = {
                        "domain": "talahub.net",
                        "root": "/srv/trading-bot/app/storefront_dist",
                        "ssl_dir": "/etc/letsencrypt/live/talahub.net",
                        "upstream": "trading_bot_api",
                    }
                    kwargs[option] = value
                    with self.assertRaises(render_nginx.RenderError) as ctx:
                        render_nginx.render_config("finland", **kwargs)
                    self.assertIn(
                        f"--{option.replace('_', '-')}", str(ctx.exception)
                    )

    def test_sni_snippet_wildcard_regex_is_exactly_one_label(self):
        snippet = render_nginx.sni_snippet("talahub.net")
        self.assertIn("map $ssl_preread_server_name", snippet)
        self.assertIn("talahub.net 127.0.0.1:8443;", snippet)
        regex_entries = [
            line.strip()
            for line in snippet.splitlines()
            if line.strip().startswith("~*")
        ]
        self.assertEqual(len(regex_entries), 1)
        regex = regex_entries[0].split()[0][2:]
        self.assertTrue(re.search(regex, "sub.talahub.net"))
        self.assertTrue(re.search(regex, "a-1.talahub.net"))
        self.assertFalse(re.search(regex, "eviltalahub.net"))
        self.assertFalse(re.search(regex, "talahub.net.evil.com"))
        self.assertFalse(re.search(regex, "a.b.talahub.net"))

    def test_cli_renders_to_stdout_or_output_file_and_validates_flags(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = render_nginx.main(["--mode", "iran", "--domain", "talahub.net"])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("listen 443 ssl;", stdout.getvalue())

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        output_path = Path(tmp.name) / "storefront.conf"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = render_nginx.main(
                [
                    "--mode",
                    "finland",
                    "--domain",
                    "talahub.net",
                    "--root",
                    "/srv/trading-bot/app/storefront_dist",
                    "--ssl-dir",
                    "/etc/letsencrypt/live/talahub.net",
                    "--upstream",
                    "trading_bot_api",
                    "--output",
                    str(output_path),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            output_path.read_text(encoding="utf-8"),
            render_nginx.render_config("finland", domain="talahub.net"),
        )
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(render_nginx.main(["--mode", "finland", "--domain", "bad;domain"]), 1)
            self.assertEqual(render_nginx.main([]), 2)




class PackagingAndDeployWiringTests(unittest.TestCase):
    def setUp(self):
        self.dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.dockerfile_iran = (REPO_ROOT / "Dockerfile.iran").read_text(encoding="utf-8")
        self.dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
        self.deploy = (REPO_ROOT / "deploy.sh").read_text(encoding="utf-8")

    def test_dockerfiles_copy_the_storefront_build(self):
        self.assertIn("ARG STOREFRONT_DIST_DIR=storefront_dist", self.dockerfile)
        self.assertIn(
            "COPY ${FRONTEND_DIST_DIR}/ /app/mini_app_dist/", self.dockerfile
        )
        self.assertIn(
            "COPY ${STOREFRONT_DIST_DIR}/ /app/storefront_dist/", self.dockerfile
        )
        self.assertIn("COPY mini_app_dist/ /app/mini_app_dist/", self.dockerfile_iran)
        self.assertIn("COPY storefront_dist/ /app/storefront_dist/", self.dockerfile_iran)

    def test_dockerignore_excludes_the_storefront_sources(self):
        self.assertIn("\nfrontend/\n", self.dockerignore)
        self.assertIn("\nstorefront_frontend/\n", self.dockerignore)
        self.assertGreater(
            self.dockerignore.index("\nstorefront_frontend/\n"),
            self.dockerignore.index("\nfrontend/\n"),
        )
        self.assertNotIn("\nstorefront_dist/\n", self.dockerignore)

    def test_deploy_builds_storefront_after_frontend_for_every_target(self):
        for name in ("storefront_build_signature()", "build_storefront_frontend()"):
            self.assertIn(name, self.deploy)
        self.assertIn('STOREFRONT_FRONTEND_DIR="$PROJECT_DIR/storefront_frontend"', self.deploy)
        self.assertIn('STOREFRONT_DIST_DIR="$PROJECT_DIR/storefront_dist"', self.deploy)
        self.assertIn(
            'STOREFRONT_SIGNATURE_FILE="$DEPLOY_STATE_DIR/storefront-build.signature"',
            self.deploy,
        )
        case_block = self.deploy.split('case "$TARGET" in', 1)[1].split("esac", 1)[0]
        for target in ("frontend", "iran", "foreign", "all"):
            section = case_block.split(f"\n    {target})", 1)[1].split(";;", 1)[0]
            with self.subTest(target=target):
                self.assertIn("build_frontend", section)
                self.assertIn("build_storefront_frontend", section)
                self.assertLess(
                    section.index("build_frontend"),
                    section.index("build_storefront_frontend"),
                )

    def test_deploy_signatures_and_iran_sync_cover_storefront_dist(self):
        signature = split_function(self.deploy, "storefront_build_signature")
        for rel in (
            "storefront_frontend/package.json",
            "storefront_frontend/package-lock.json",
            "storefront_frontend/vite.config.ts",
            "storefront_frontend/tsconfig.json",
            "storefront_frontend/index.html",
            "storefront_frontend/public",
            "storefront_frontend/src",
        ):
            with self.subTest(rel=rel):
                self.assertIn(rel, signature)

        build = split_function(self.deploy, "build_storefront_frontend")
        for token in (
            "npm ci --silent",
            "npm ci --legacy-peer-deps --silent",
            'NODE_OPTIONS="--max-old-space-size=1024" npm run build',
            'chmod -R 755 "$STOREFRONT_DIST_DIR"',
            '"$STOREFRONT_SIGNATURE_FILE"',
        ):
            with self.subTest(token=token):
                self.assertIn(token, build)

        foreign_signature = split_function(self.deploy, "foreign_image_signature")
        self.assertIn("mini_app_dist", foreign_signature)
        self.assertIn("storefront_dist", foreign_signature)

        deploy_iran = split_function(self.deploy, "deploy_iran")
        self.assertIn("--exclude 'storefront_frontend'", deploy_iran)
        self.assertIn("--exclude 'storefront_dist'", deploy_iran)
        self.assertIn(
            '"$STOREFRONT_DIST_DIR/" "$IRAN_USER@$IRAN_HOST:$IRAN_PROJECT_DIR/storefront_dist/"',
            deploy_iran,
        )

    def test_certbot_hook_wrappers_are_executable_and_delegate(self):
        wrappers = (
            ("scripts/certbot_arvan_auth_hook.sh", "certbot-auth"),
            ("scripts/certbot_arvan_cleanup_hook.sh", "certbot-cleanup"),
        )
        for relative_path, subcommand in wrappers:
            path = REPO_ROOT / relative_path
            with self.subTest(path=relative_path):
                self.assertTrue(path.is_file())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
                text = path.read_text(encoding="utf-8")
                self.assertTrue(text.startswith("#!/usr/bin/env bash\nset -euo pipefail\n"))
                self.assertIn(
                    f'exec /usr/bin/python3 "${{SCRIPT_DIR}}/arvan_dns.py" {subcommand} "$@"',
                    text,
                )
        for relative_path in PHASE6_ARVAN_SCRIPTS:
            self.assertEqual(
                stat.S_IMODE((REPO_ROOT / relative_path).stat().st_mode), 0o755
            )

    def test_phase6_artifacts_contain_no_hardcoded_deployment_identities(self):
        artifacts = (
            "scripts/arvan_dns.py",
            "scripts/render_storefront_nginx.py",
            "scripts/certbot_arvan_auth_hook.sh",
            "scripts/certbot_arvan_cleanup_hook.sh",
            "deploy/production/nginx-storefront-finland.conf.template",
            "deploy/production/nginx-storefront-iran-https.conf.template",
            "deploy.sh",
            "Dockerfile",
            "Dockerfile.iran",
            ".dockerignore",
        )
        for relative_path in artifacts:
            text = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
            for identity in FORBIDDEN_IDENTITIES:
                with self.subTest(path=relative_path, identity=identity):
                    self.assertNotIn(identity, text)


if __name__ == "__main__":
    unittest.main()

