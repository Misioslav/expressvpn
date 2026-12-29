#!/usr/bin/env python3
"""Credential-free regression tests for files/control-server.sh.

Exercises strict request parsing/limits, JSON error responses, endpoint
contracts, route/auth behavior, desired-state coordination and concurrency
using staged runtime scripts and fake local helpers. No account, TUN device,
external network or production credentials are required.
"""

from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
FILES_DIR = REPO_ROOT / "files"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(FILES_DIR) not in sys.path:
    sys.path.insert(0, str(FILES_DIR))

import supervisor  # noqa: E402
from supervisor_lifecycle_test import _write_exec, base_env, stage_sandbox  # noqa: E402

AUTH_USER = "admin"
AUTH_PASS = "test-password"
AUTH_API_KEY = "test-api-key"
BASIC_HEADER = "Basic " + base64.b64encode(f"{AUTH_USER}:{AUTH_PASS}".encode()).decode()


def build_request(
    method: str,
    target: str,
    *,
    headers: list[tuple[str, str]] | None = None,
    body: bytes | str = b"",
    version: str = "HTTP/1.1",
) -> bytes:
    if isinstance(body, str):
        body = body.encode("utf-8")
    lines = [f"{method} {target} {version}".encode("ascii")]
    for name, value in headers or []:
        lines.append(f"{name}: {value}".encode("latin-1"))
    lines.append(b"")
    return b"\r\n".join(lines) + b"\r\n" + body


def auth_headers(*, api_key: bool = False) -> list[tuple[str, str]]:
    if api_key:
        return [("X-API-Key", AUTH_API_KEY)]
    return [("Authorization", BASIC_HEADER)]


def path_without(sb: dict[str, Path], command: str) -> str:
    """Build a PATH where the staged bin shadows host helpers and `command` is absent."""
    entries = [str(sb["bin"])]
    for entry in os.environ.get("PATH", "").split(":"):
        if not entry or entry == str(sb["bin"]):
            continue
        if (Path(entry) / command).exists():
            continue
        entries.append(entry)
    return ":".join(entries)


def parse_response(raw: bytes) -> tuple[int, dict[str, str], Any]:
    assert b"\r\n\r\n" in raw, f"response missing header terminator: {raw!r}"
    head, body = raw.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    status_line = lines[0]
    parts = status_line.split(" ", 2)
    assert len(parts) >= 2 and parts[0].startswith("HTTP/1."), f"bad status line: {status_line!r}"
    status = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    assert headers.get("content-type") == "application/json", f"expected JSON content type, got {headers!r}"
    data = json.loads(body.decode("utf-8")) if body else None
    assert isinstance(data, (dict, list)), f"expected JSON body, got {data!r}"
    return status, headers, data


class ControlApiTests(unittest.TestCase):
    def _stage(self) -> tuple[tempfile.TemporaryDirectory[str], dict[str, Path], Path]:
        td = tempfile.TemporaryDirectory(prefix="evpn-ctrl-")
        sb = stage_sandbox(Path(td.name))
        auth_toml = sb["tmp"] / "config.toml"
        auth_toml.write_text(
            '[[roles]]\n'
            'name = "admin"\n'
            'routes = ["*"]\n'
            'auth = "basic"\n'
            f'username = "{AUTH_USER}"\n'
            f'password = "{AUTH_PASS}"\n\n'
            '[[roles]]\n'
            'name = "readonly"\n'
            'routes = ["GET /v1/status", "GET /v1/health"]\n'
            'auth = "apikey"\n'
            f'apikey = "{AUTH_API_KEY}"\n',
            encoding="utf-8",
        )
        self._write_helpers(sb)
        return td, sb, auth_toml

    def _write_helpers(self, sb: dict[str, Path]) -> None:
        _write_exec(
            sb["expressvpn"] / "dnsleaktest.sh",
            """#!/usr/bin/env bash
case "${FAKE_DNSLEAK_MODE:-ok}" in
  invalid) echo "NOT-JSON-FROM-UPSTREAM"; exit 0 ;;
  fail) echo "dnsleak error" >&2; exit 1 ;;
  *) printf '[{"type":"ip","ip":"198.51.100.42"},{"type":"dns","ip":"10.255.0.1"},{"type":"conclusion","ip":"DNS may not be leaking."}]\\n' ;;
esac
""",
        )
        _write_exec(
            sb["bin"] / "cloudflare-speed-cli",
            """#!/usr/bin/env bash
case "${FAKE_SPEED_MODE:-ok}" in
  fail) echo "network error" >&2; exit 1 ;;
  invalid) echo "NOT-JSON-FROM-SPEEDTEST" ;;
  *) printf '{"download_mbps":250.5,"upload_mbps":45.2,"latency_ms":12.3}\\nSaved: /tmp/speed.json\\n' ;;
esac
""",
        )
        _write_exec(
            sb["bin"] / "curl",
            """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_CURL_LOG:-/dev/null}"
url="${@: -1}"
case "$url" in
  https://ipinfo.io/ip) printf '198.51.100.42\\n' ;;
  https://ipinfo.io) printf '{"ip":"198.51.100.42","country":"DE","city":"Berlin","org":"AS64512 Example VPN"}\\n' ;;
  https://hc-ping.com/*) printf 'OK\\n' ;;
  *) printf '{}\\n' ;;
esac
""",
        )

    def _env(self, sb: dict[str, Path], auth_toml: Path, **extra: str) -> dict[str, str]:
        env = base_env(
            sb,
            DESIRED_STATE_FILE=str(sb["desired_state"]),
            FAKE_CURL_LOG=str(sb["logs"] / "curl.log"),
            FAKE_CTL_STATE_FILE=str(sb["tmp"] / "ctl_state"),
        )
        env["AUTH_CONFIG"] = str(auth_toml)
        env.update(extra)
        return env

    def _run(
        self,
        sb: dict[str, Path],
        auth_toml: Path,
        request: bytes,
        **extra: str,
    ) -> tuple[int, dict[str, str], Any, subprocess.CompletedProcess[bytes]]:
        env = self._env(sb, auth_toml, **extra)
        proc = subprocess.run(
            ["bash", str(sb["expressvpn"] / "control-server.sh"), "--handle"],
            input=request,
            env=env,
            capture_output=True,
            timeout=15,
        )
        status, headers, data = parse_response(proc.stdout)
        return status, headers, data, proc

    def test_malformed_requests_return_json_400_without_crashing(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            cases: list[tuple[str, bytes]] = [
                ("empty request", b""),
                ("missing HTTP version", b"GET /v1/health\r\n\r\n"),
                ("invalid method charset", build_request("G@T", "/v1/health", headers=auth)),
                ("unsupported HTTP version", build_request("GET", "/v1/health", headers=auth, version="HTTP/2.0")),
                ("invalid request target", build_request("GET", "v1/health", headers=auth)),
                (
                    "malformed Content-Length abc",
                    build_request("POST", "/v1/connect", headers=[*auth, ("Content-Length", "abc")]),
                ),
                (
                    "negative Content-Length",
                    build_request("POST", "/v1/connect", headers=[*auth, ("Content-Length", "-1")]),
                ),
                (
                    "signed Content-Length",
                    build_request("POST", "/v1/connect", headers=[*auth, ("Content-Length", "+2")], body=b"{}"),
                ),
                (
                    "duplicate Content-Length",
                    build_request(
                        "POST",
                        "/v1/connect",
                        headers=[*auth, ("Content-Length", "2"), ("Content-Length", "2")],
                        body=b"{}",
                    ),
                ),
                (
                    "Transfer-Encoding unsupported",
                    build_request(
                        "POST",
                        "/v1/connect",
                        headers=[*auth, ("Transfer-Encoding", "chunked")],
                    ),
                ),
                (
                    "malformed header no colon",
                    build_request("GET", "/v1/health", headers=[*auth, ("BrokenHeader", "x")]).replace(
                        b"BrokenHeader: x", b"BrokenHeader"
                    ),
                ),
                (
                    "obsolete header folding",
                    build_request("GET", "/v1/health", headers=auth).replace(
                        b"\r\n\r\n", b"\r\n folded: value\r\n\r\n", 1
                    ),
                ),
                (
                    "incomplete body",
                    build_request(
                        "POST",
                        "/v1/connect",
                        headers=[*auth, ("Content-Length", "10")],
                        body=b"{}",
                    ),
                ),
                (
                    "body contains NUL",
                    build_request(
                        "POST",
                        "/v1/connect",
                        headers=[*auth, ("Content-Length", "3")],
                        body=b"{\x00}",
                    ),
                ),
            ]
            for name, request in cases:
                with self.subTest(name=name):
                    status, headers, data, proc = self._run(sb, auth_toml, request)
                    self.assertEqual(status, 400, msg=f"{name}: {data!r} stderr={proc.stderr!r}")
                    self.assertIn("error", data)
                    self.assertTrue(data["error"])
                    self.assertEqual(proc.returncode, 0)
        finally:
            td.cleanup()

    def test_request_size_limits_return_413_json(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            oversized_line = build_request("GET", "/v1/health?" + "a" * 9000, headers=auth)
            oversized_header = build_request("GET", "/v1/health", headers=[*auth, ("X-Long", "a" * 40000)])
            too_many_headers = build_request(
                "GET",
                "/v1/health",
                headers=[*auth, *[(f"X-H-{i}", "v") for i in range(120)]],
            )
            oversized_body = build_request(
                "POST",
                "/v1/connect",
                headers=[*auth, ("Content-Length", "65537")],
            )
            for name, request in (
                ("request line", oversized_line),
                ("header line", oversized_header),
                ("header count", too_many_headers),
                ("declared body", oversized_body),
            ):
                with self.subTest(name=name):
                    status, headers, data, proc = self._run(sb, auth_toml, request)
                    self.assertEqual(status, 413, msg=f"{name}: {data!r} stderr={proc.stderr!r}")
                    self.assertTrue(data.get("error"))
                    self.assertEqual(proc.returncode, 0)

            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("GET", "/v1/health?ok", headers=auth),
                CONTROL_MAX_REQUEST_LINE_BYTES="8",
            )
            self.assertEqual(status, 413)
            self.assertTrue(data.get("error"))

            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/connect",
                    headers=[*auth, ("Content-Length", "9")],
                    body=b'{"a":"b"}',
                ),
                CONTROL_MAX_BODY_BYTES="8",
            )
            self.assertEqual(status, 413)
            self.assertTrue(data.get("error"))

            # An exactly-at-limit JSON body is accepted.
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/connect",
                    headers=[*auth, ("Content-Length", "8")],
                    body=b'{"a": 1}',
                ),
                CONTROL_MAX_BODY_BYTES="8",
            )
            self.assertEqual(status, 200, msg=data)
            self.assertTrue(data.get("success"))
        finally:
            td.cleanup()

    def test_header_case_insensitivity_auth_and_no_secret_logging(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            request = build_request(
                "GET",
                "/v1/health",
                headers=[("aUtHoRiZaTiOn", BASIC_HEADER)],
            )
            status, headers, data, proc = self._run(sb, auth_toml, request)
            self.assertEqual(status, 200, msg=data)
            self.assertNotIn(AUTH_PASS, proc.stderr.decode(errors="replace"))
            self.assertNotIn(BASIC_HEADER, proc.stderr.decode(errors="replace"))

            request = build_request(
                "GET",
                "/v1/status",
                headers=[("x-ApI-kEy", AUTH_API_KEY)],
            )
            status, _, data, proc = self._run(sb, auth_toml, request)
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(data.get("connected"), True)
            self.assertNotIn(AUTH_API_KEY, proc.stderr.decode(errors="replace"))

            status, _, data, _ = self._run(sb, auth_toml, build_request("GET", "/v1/health"))
            self.assertEqual(status, 401)
            self.assertIn("error", data)

            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("GET", "/v1/status", headers=[("X-API-Key", "wrong-key")]),
            )
            self.assertEqual(status, 401)
            self.assertIn("error", data)

            readonly_toml = sb["tmp"] / "readonly.toml"
            readonly_toml.write_text(
                '[[roles]]\nname = "readonly"\nroutes = ["GET /v1/status"]\n'
                'auth = "apikey"\n'
                f'apikey = "{AUTH_API_KEY}"\n',
                encoding="utf-8",
            )
            status, _, data, _ = self._run(
                sb,
                readonly_toml,
                build_request("POST", "/v1/disconnect", headers=auth_headers(api_key=True)),
            )
            self.assertEqual(status, 403)
            self.assertIn("error", data)
        finally:
            td.cleanup()

    def test_auth_config_fail_closed_and_validation(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            missing = sb["tmp"] / "missing.toml"
            status, _, data, proc = self._run(
                sb,
                missing,
                build_request("GET", "/v1/health"),
                CONTROL_AUTH_TYPE="",
            )
            self.assertEqual(status, 500, msg=data)
            self.assertEqual(data.get("error"), "Authentication configuration missing")
            self.assertIn("Authentication configuration missing", proc.stderr.decode(errors="replace"))

            invalid_configs: dict[str, str] = {
                "empty roles": "roles = []\n",
                "missing roles": "foo = 'bar'\n",
                "malformed TOML": "[[roles]\nbad = toml\n",
                "roles not list": 'roles = "admin"\n',
                "role not table": "roles = [1]\n",
                "unsupported auth type": '[[roles]]\nname = "x"\nauth = "oauth"\n',
                "missing auth type": '[[roles]]\nname = "x"\nusername = "u"\npassword = "p"\n',
                "basic missing credentials": '[[roles]]\nname = "x"\nauth = "basic"\nusername = "u"\n',
                "api_key missing key": '[[roles]]\nname = "x"\nauth = "api_key"\n',
                "routes wrong type": (
                    '[[roles]]\nname = "x"\nauth = "basic"\nusername = "u"\npassword = "p"\n'
                    'routes = "GET /v1/health"\n'
                ),
            }
            for name, content in invalid_configs.items():
                with self.subTest(name=name):
                    bad_toml = sb["tmp"] / f"bad-{name.replace(' ', '-')}.toml"
                    bad_toml.write_text(content, encoding="utf-8")
                    status, _, data, proc = self._run(
                        sb,
                        bad_toml,
                        build_request("GET", "/v1/health"),
                    )
                    self.assertEqual(status, 500, msg=f"{name}: {data!r}")
                    self.assertEqual(data.get("error"), "Authentication configuration invalid")
                    self.assertTrue(proc.stderr.decode(errors="replace").strip())

            # Environment role validation.
            env_cases = (
                ("env basic missing password", {"CONTROL_AUTH_TYPE": "basic", "CONTROL_AUTH_USER": "u"}, 500),
                ("env api_key missing key", {"CONTROL_AUTH_TYPE": "api_key"}, 500),
                ("env unsupported type", {"CONTROL_AUTH_TYPE": "oauth"}, 500),
            )
            for name, overrides, expected in env_cases:
                with self.subTest(name=name):
                    status, _, data, _ = self._run(
                        sb,
                        missing,
                        build_request("GET", "/v1/health"),
                        **overrides,
                    )
                    self.assertEqual(status, expected, msg=data)
                    self.assertIn("error", data)

            # Valid environment roles require explicit routes (including "*" for unrestricted access).
            env_basic = {
                "CONTROL_AUTH_TYPE": "basic",
                "CONTROL_AUTH_USER": "envadmin",
                "CONTROL_AUTH_PASSWORD": "env-pass",
                "CONTROL_AUTH_ROUTES": "*",
            }
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request(
                    "GET",
                    "/v1/health",
                    headers=[("Authorization", "Basic " + base64.b64encode(b"envadmin:env-pass").decode())],
                ),
                **env_basic,
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/health"),
                **env_basic,
            )
            self.assertEqual(status, 401, msg=data)

            # Unset, empty, or whitespace/comma-only CONTROL_AUTH_ROUTES fail closed with 403.
            env_basic_header = [("Authorization", "Basic " + base64.b64encode(b"envadmin:env-pass").decode())]
            for label, env_base, req_headers in (
                ("basic", {k: v for k, v in env_basic.items() if k != "CONTROL_AUTH_ROUTES"}, env_basic_header),
                (
                    "api_key",
                    {"CONTROL_AUTH_TYPE": "api_key", "CONTROL_API_KEY": "env-api-key"},
                    [("X-API-Key", "env-api-key")],
                ),
                ("none", {"CONTROL_AUTH_TYPE": "none"}, []),
            ):
                for routes_label, route_override in (
                    ("unset", {}),
                    ("empty", {"CONTROL_AUTH_ROUTES": ""}),
                    ("whitespace-commas", {"CONTROL_AUTH_ROUTES": " ,  , "}),
                ):
                    with self.subTest(env_auth=label, routes=routes_label):
                        env_vars = dict(env_base)
                        env_vars.update(route_override)
                        status, _, data, proc = self._run(
                            sb,
                            missing,
                            build_request("GET", "/v1/health", headers=req_headers),
                            **env_vars,
                        )
                        self.assertEqual(status, 403, msg=f"{label}/{routes_label}: {data!r}")
                        self.assertIn("Route not permitted", data.get("error", ""))
                        stderr = proc.stderr.decode(errors="replace")
                        self.assertIn("no routes configured", stderr)
                        self.assertNotIn("env-pass", stderr)
                        self.assertNotIn("env-api-key", stderr)

            env_api_key_wildcard = {
                "CONTROL_AUTH_TYPE": "api_key",
                "CONTROL_API_KEY": "env-api-key",
                "CONTROL_AUTH_ROUTES": " * ",
            }
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/status", headers=[("X-API-Key", "env-api-key")]),
                **env_api_key_wildcard,
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/status"),
                **env_api_key_wildcard,
            )
            self.assertEqual(status, 401, msg=data)

            env_none_wildcard = {"CONTROL_AUTH_TYPE": "none", "CONTROL_AUTH_ROUTES": "*"}
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/status"),
                **env_none_wildcard,
            )
            self.assertEqual(status, 200, msg=data)

            env_basic_bounded = {
                "CONTROL_AUTH_TYPE": "basic",
                "CONTROL_AUTH_USER": "envadmin",
                "CONTROL_AUTH_PASSWORD": "env-pass",
                "CONTROL_AUTH_ROUTES": "GET /v1/health",
            }
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/health", headers=env_basic_header),
                **env_basic_bounded,
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/status", headers=env_basic_header),
                **env_basic_bounded,
            )
            self.assertEqual(status, 403, msg=data)

            env_api_key = {
                "CONTROL_AUTH_TYPE": "api_key",
                "CONTROL_API_KEY": "env-api-key",
                "CONTROL_AUTH_ROUTES": "GET /v1/health",
            }
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/health", headers=[("X-API-Key", "env-api-key")]),
                **env_api_key,
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/health", headers=[("Authorization", "Bearer env-api-key")]),
                **env_api_key,
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/status", headers=[("X-API-Key", "env-api-key")]),
                **env_api_key,
            )
            self.assertEqual(status, 403, msg=data)

            env_none = {"CONTROL_AUTH_TYPE": "none", "CONTROL_AUTH_ROUTES": "GET /v1/health"}
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/health"),
                **env_none,
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                missing,
                build_request("GET", "/v1/status"),
                **env_none,
            )
            self.assertEqual(status, 403, msg=data)

            # File config takes precedence; malformed/empty config never opens access
            # even when CONTROL_AUTH_TYPE=none is set.
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("GET", "/v1/health"),
                CONTROL_AUTH_TYPE="none",
            )
            self.assertEqual(status, 401, msg=data)
            bad_toml = sb["tmp"] / "bad-with-env.toml"
            bad_toml.write_text("roles = []\n", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                bad_toml,
                build_request("GET", "/v1/health"),
                CONTROL_AUTH_TYPE="none",
            )
            self.assertEqual(status, 500, msg=data)
        finally:
            td.cleanup()

    def test_auth_routes_reload_and_secret_safety(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            # Missing, empty, or whitespace-only TOML routes fail closed with 403;
            # explicit routes = ["*"] is required for unrestricted access.
            basic = [("Authorization", "Basic " + base64.b64encode(b"admin:pw").decode())]
            for auth_label, auth_block, req_headers in (
                (
                    "basic",
                    'auth = "basic"\nusername = "admin"\npassword = "pw"\n',
                    basic,
                ),
                (
                    "api_key",
                    'auth = "api_key"\napi_key = "role-secret-key"\n',
                    [("X-API-Key", "role-secret-key")],
                ),
                (
                    "none",
                    'auth = "none"\n',
                    [],
                ),
            ):
                for routes_label, routes_line in (
                    ("missing", ""),
                    ("empty", "routes = []\n"),
                    ("whitespace", 'routes = ["", "   "]\n'),
                ):
                    with self.subTest(toml_auth=auth_label, routes=routes_label):
                        cfg = sb["tmp"] / f"{auth_label}-{routes_label}.toml"
                        cfg.write_text(
                            f'[[roles]]\nname = "{auth_label}-role"\n{routes_line}{auth_block}',
                            encoding="utf-8",
                        )
                        status, _, data, proc = self._run(
                            sb,
                            cfg,
                            build_request("GET", "/v1/status", headers=req_headers),
                        )
                        self.assertEqual(status, 403, msg=f"{auth_label}/{routes_label}: {data!r}")
                        self.assertIn("Route not permitted", data.get("error", ""))
                        stderr = proc.stderr.decode(errors="replace")
                        self.assertIn("no routes configured", stderr)
                        self.assertNotIn("role-secret-key", stderr)

                with self.subTest(toml_auth=auth_label, routes="wildcard"):
                    cfg = sb["tmp"] / f"{auth_label}-wildcard.toml"
                    cfg.write_text(
                        f'[[roles]]\nname = "{auth_label}-wild"\nroutes = ["*"]\n{auth_block}',
                        encoding="utf-8",
                    )
                    status, _, data, _ = self._run(
                        sb,
                        cfg,
                        build_request("GET", "/v1/status", headers=req_headers),
                    )
                    self.assertEqual(status, 200, msg=f"{auth_label}/wildcard: {data!r}")
                    if auth_label != "none":
                        status, _, data, _ = self._run(
                            sb,
                            cfg,
                            build_request("GET", "/v1/status"),
                        )
                        self.assertEqual(status, 401, msg=f"{auth_label}/wildcard unauth: {data!r}")

            # Bounded allowlist for basic auth.
            basic_bounded_toml = sb["tmp"] / "basic-bounded.toml"
            basic_bounded_toml.write_text(
                '[[roles]]\nname = "basic-ro"\nroutes = ["GET /v1/health"]\n'
                'auth = "basic"\nusername = "admin"\npassword = "pw"\n',
                encoding="utf-8",
            )
            status, _, data, _ = self._run(
                sb,
                basic_bounded_toml,
                build_request("GET", "/v1/health", headers=basic),
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                basic_bounded_toml,
                build_request("GET", "/v1/status", headers=basic),
            )
            self.assertEqual(status, 403, msg=data)

            # Empty routes on one role never widen access alongside another bounded role.
            mixed_toml = sb["tmp"] / "mixed-routes.toml"
            mixed_toml.write_text(
                '[[roles]]\nname = "disabled"\nroutes = []\n'
                'auth = "basic"\nusername = "admin"\npassword = "pw"\n\n'
                '[[roles]]\nname = "readonly"\nroutes = ["GET /v1/health"]\n'
                'auth = "apikey"\napikey = "key-1"\n',
                encoding="utf-8",
            )
            status, _, data, _ = self._run(
                sb,
                mixed_toml,
                build_request("GET", "/v1/health", headers=basic),
            )
            self.assertEqual(status, 401, msg=data)
            status, _, data, _ = self._run(
                sb,
                mixed_toml,
                build_request("GET", "/v1/status", headers=basic),
            )
            self.assertEqual(status, 403, msg=data)
            status, _, data, _ = self._run(
                sb,
                mixed_toml,
                build_request("GET", "/v1/health", headers=[("X-API-Key", "key-1")]),
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                mixed_toml,
                build_request("GET", "/v1/status", headers=[("X-API-Key", "key-1")]),
            )
            self.assertEqual(status, 403, msg=data)

            explicit_toml = sb["tmp"] / "explicit.toml"
            explicit_toml.write_text(
                '[[roles]]\nname = "readonly"\nroutes = ["GET /v1/health"]\n'
                'auth = "apikey"\n'
                'apikey = "key-1"\n',
                encoding="utf-8",
            )
            status, _, data, _ = self._run(
                sb,
                explicit_toml,
                build_request("GET", "/v1/health", headers=[("X-API-Key", "key-1")]),
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                explicit_toml,
                build_request("GET", "/v1/status", headers=[("X-API-Key", "key-1")]),
            )
            self.assertEqual(status, 403, msg=data)
            status, _, data, _ = self._run(
                sb,
                explicit_toml,
                build_request("GET", "/v1/health", headers=[("X-API-Key", "wrong")]),
            )
            self.assertEqual(status, 401, msg=data)

            # Bearer token support for api_key roles.
            status, _, data, _ = self._run(
                sb,
                explicit_toml,
                build_request("GET", "/v1/health", headers=[("Authorization", "Bearer key-1")]),
            )
            self.assertEqual(status, 200, msg=data)

            # Inline config with auth="none" is explicit opt-in for its routes.
            none_toml = sb["tmp"] / "none.toml"
            none_toml.write_text(
                '[[roles]]\nname = "open"\nroutes = ["GET /v1/health"]\nauth = "none"\n',
                encoding="utf-8",
            )
            status, _, data, _ = self._run(
                sb,
                none_toml,
                build_request("GET", "/v1/health"),
            )
            self.assertEqual(status, 200, msg=data)
            status, _, data, _ = self._run(
                sb,
                none_toml,
                build_request("GET", "/v1/status"),
            )
            self.assertEqual(status, 403, msg=data)

            # Config reload: new credentials work, old credentials fail.
            reload_toml = sb["tmp"] / "reload.toml"
            reload_toml.write_text(
                '[[roles]]\nname = "admin"\nroutes = ["*"]\nauth = "basic"\n'
                'username = "admin"\npassword = "old-pw"\n',
                encoding="utf-8",
            )
            old_auth = [("Authorization", "Basic " + base64.b64encode(b"admin:old-pw").decode())]
            new_auth = [("Authorization", "Basic " + base64.b64encode(b"admin:new-pw").decode())]
            status, _, _, _ = self._run(
                sb,
                reload_toml,
                build_request("GET", "/v1/health", headers=old_auth),
            )
            self.assertEqual(status, 200)
            reload_toml.write_text(
                '[[roles]]\nname = "admin"\nroutes = ["*"]\nauth = "basic"\n'
                'username = "admin"\npassword = "new-pw"\n',
                encoding="utf-8",
            )
            status, _, _, _ = self._run(
                sb,
                reload_toml,
                build_request("GET", "/v1/health", headers=old_auth),
            )
            self.assertEqual(status, 401)
            status, _, _, _ = self._run(
                sb,
                reload_toml,
                build_request("GET", "/v1/health", headers=new_auth),
            )
            self.assertEqual(status, 200)

            # Reloading to malformed/empty config fails closed, not open.
            reload_toml.write_text("roles = []\n", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                reload_toml,
                build_request("GET", "/v1/health", headers=new_auth),
            )
            self.assertEqual(status, 500, msg=data)
            reload_toml.unlink()
            status, _, data, _ = self._run(
                sb,
                reload_toml,
                build_request("GET", "/v1/health"),
                CONTROL_AUTH_TYPE="",
            )
            self.assertEqual(status, 500, msg=data)

            # Failed authentication never logs supplied secrets.
            wrong_headers = [("Authorization", "Basic " + base64.b64encode(b"admin:wrong-secret-pw").decode())]
            status, _, _, proc = self._run(
                sb,
                auth_toml,
                build_request("GET", "/v1/health", headers=wrong_headers),
            )
            self.assertEqual(status, 401)
            stderr = proc.stderr.decode(errors="replace")
            self.assertNotIn("wrong-secret-pw", stderr)
            self.assertNotIn(wrong_headers[0][1], stderr)
        finally:
            td.cleanup()

    def test_repository_example_auth_config_is_accepted(self) -> None:
        td, sb, _ = self._stage()
        try:
            example_config = Path(__file__).resolve().parents[1] / "example" / "config.toml.example"
            status, _, data, _ = self._run(
                sb,
                example_config,
                build_request(
                    "GET",
                    "/v1/health",
                    headers=[
                        (
                            "Authorization",
                            "Basic " + base64.b64encode(b"admin:changeme").decode(),
                        )
                    ],
                ),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(data.get("status"), "ok")

            status, _, data, _ = self._run(
                sb,
                example_config,
                build_request(
                    "GET",
                    "/v1/status",
                    headers=[("X-API-Key", "your-secret-api-key")],
                ),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(data.get("connected"), True)

            status, _, data, _ = self._run(
                sb,
                example_config,
                build_request("GET", "/v1/health"),
            )
            self.assertEqual(status, 401, msg=data)
        finally:
            td.cleanup()

    def test_documented_endpoints_and_method_errors(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            checks: list[tuple[str, str, bytes | None, Any]] = [
                ("GET", "/v1/health", None, lambda d: d["status"] == "ok" and "timestamp" in d),
                (
                    "GET",
                    "/v1/status",
                    None,
                    lambda d: d["connected"] is True
                    and d["server"] == "germany-frankfurt-1"
                    and d["ip"] == "10.8.0.2"
                    and d["status"] == "Connected to smart",
                ),
                ("GET", "/v1/vpn/status", None, lambda d: d["status"] == "running"),
                (
                    "GET",
                    "/v1/vpn/settings",
                    None,
                    lambda d: d["protocol"] == "lightwayudp"
                    and d["region"] == "germany-frankfurt-1"
                    and d["allow_lan"] == "true",
                ),
                ("GET", "/v1/servers", None, lambda d: isinstance(d, list) and d[0] == "smart"),
                ("GET", "/v1/ip", None, lambda d: d["ip"] == "198.51.100.42"),
                ("GET", "/v1/publicip/ip", None, lambda d: d["public_ip"] == "198.51.100.42"),
                ("GET", "/v1/dns", None, lambda d: d["dns_servers"] == ["1.1.1.1"]),
                ("GET", "/v1/dns/status", None, lambda d: d["status"] == "running"),
                ("GET", "/v1/dnsleak", None, lambda d: d["dns_servers_found"] == ["10.255.0.1"]),
                ("GET", "/v1/speedtest", None, lambda d: d["download_mbps"] == 250.5),
            ]
            for method, path, body, predicate in checks:
                with self.subTest(path=path):
                    req_body = body or b""
                    headers = list(auth)
                    if req_body:
                        headers.append(("Content-Length", str(len(req_body))))
                    request = build_request(method, path, headers=headers, body=req_body)
                    status, _, data, proc = self._run(sb, auth_toml, request)
                    self.assertEqual(status, 200, msg=f"{path}: {data!r} stderr={proc.stderr!r}")
                    self.assertTrue(predicate(data), msg=f"{path}: unexpected {data!r}")

            for method, path in (("POST", "/v1/health"), ("GET", "/v1/connect"), ("DELETE", "/v1/status")):
                with self.subTest(method=method, path=path):
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request(method, path, headers=auth),
                    )
                    self.assertEqual(status, 405, msg=data)
                    self.assertIn("error", data)

            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("GET", "/v1/nonexistent", headers=auth),
            )
            self.assertEqual(status, 404)
            self.assertEqual(data.get("error"), "Endpoint not found")
        finally:
            td.cleanup()

    def test_invalid_json_settings_and_connect_errors(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            for name, body, expected in (
                ("empty body", b"", 400),
                ("invalid JSON", b"not-json", 400),
                ("non-object JSON", b"[]", 400),
                ("wrong field type", b'{"protocol":123}', 400),
                ("unsupported protocol", b'{"protocol":"bogus"}', 400),
                ("invalid allow_lan", b'{"allow_lan":"maybe"}', 400),
                ("no supported settings", b"{}", 400),
            ):
                with self.subTest(name=name):
                    headers = [*auth]
                    if body:
                        headers.append(("Content-Length", str(len(body))))
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request("POST", "/v1/vpn/settings", headers=headers, body=body),
                    )
                    self.assertEqual(status, expected, msg=data)
                    self.assertTrue(data.get("error") or data.get("errors") or data.get("success") is False)
                    self.assertFalse(sb["desired_state"].exists())

            for name, body in (
                ("connect invalid JSON", b"{bad"),
                ("connect non-object", b'["x"]'),
                ("connect non-string server", b'{"server":123}'),
                ("disconnect invalid JSON", b"not-json"),
            ):
                with self.subTest(name=name):
                    path = "/v1/connect" if name.startswith("connect") else "/v1/disconnect"
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request(
                            "POST",
                            path,
                            headers=[*auth, ("Content-Length", str(len(body)))],
                            body=body,
                        ),
                    )
                    self.assertEqual(status, 400, msg=data)
                    self.assertTrue(data.get("error"))

            fail_file = sb["tmp"] / "connect.fail"
            fail_file.write_text("fail", encoding="utf-8")
            body = b'{"server":"usa ny"}'
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/connect",
                    headers=[*auth, ("Content-Length", str(len(body)))],
                    body=body,
                ),
                FAKE_CONNECT_FAIL_FILE=str(fail_file),
            )
            self.assertEqual(status, 502, msg=data)
            self.assertIs(data.get("success"), False)
            self.assertTrue(data.get("message"))
            self.assertFalse(sb["desired_state"].exists())

            initial_state = json.dumps(
                {
                    "desired_connected": True,
                    "protocol": "lightwayudp",
                    "target": "germany-frankfurt-1",
                    "updated_at": 100.0,
                },
                sort_keys=True,
            ) + "\n"
            sb["desired_state"].write_text(initial_state, encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/disconnect", headers=auth),
                FAKE_CTL_DISCONNECT_FAIL="1",
            )
            self.assertEqual(status, 502, msg=data)
            self.assertIs(data.get("success"), False)
            self.assertTrue(data.get("message"))
            # Disconnect persists desired_connected=false before invoking ctl so reconnects stay paused on CLI failure.
            after_disconnect_fail = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertIs(after_disconnect_fail.get("desired_connected"), False)
            self.assertEqual(after_disconnect_fail.get("protocol"), "lightwayudp")
            self.assertEqual(after_disconnect_fail.get("target"), "germany-frankfurt-1")
        finally:
            td.cleanup()

    def test_helper_failures_return_error_status_json(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            for mode in ("invalid", "fail"):
                with self.subTest(helper="dnsleak", mode=mode):
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request("GET", "/v1/dnsleak", headers=auth),
                        FAKE_DNSLEAK_MODE=mode,
                    )
                    self.assertEqual(status, 502, msg=data)
                    self.assertTrue(data.get("error"))
                    self.assertIn("raw_output", data)

            (sb["expressvpn"] / "dnsleaktest.sh").unlink()
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("GET", "/v1/dnsleak", headers=auth),
            )
            self.assertEqual(status, 502, msg=data)
            self.assertTrue(data.get("error"))

            for mode, expected in (("fail", 502), ("invalid", 502)):
                with self.subTest(helper="speedtest", mode=mode):
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request("GET", "/v1/speedtest", headers=auth),
                        FAKE_SPEED_MODE=mode,
                    )
                    self.assertEqual(status, expected, msg=data)
                    self.assertTrue(data.get("error"))

            (sb["bin"] / "cloudflare-speed-cli").unlink()
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("GET", "/v1/speedtest", headers=auth),
                PATH=path_without(sb, "cloudflare-speed-cli"),
            )
            self.assertEqual(status, 500, msg=data)
            self.assertTrue(data.get("error"))
        finally:
            td.cleanup()

    def test_control_actions_coordinate_desired_state(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            body = b'{"protocol":"wireguard","region":"usa new york","allow_lan":false}'
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/vpn/settings",
                    headers=[*auth, ("Content-Length", str(len(body)))],
                    body=body,
                ),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertTrue(data.get("success"))
            self.assertEqual(data.get("region"), "usa-new-york")
            self.assertIn("protocol", data.get("applied", []))
            self.assertIn("region", data.get("applied", []))
            self.assertIn("allow_lan", data.get("applied", []))
            ctl_log = sb["ctl_log"].read_text(encoding="utf-8")
            self.assertIn("set protocol wireguard", ctl_log)
            self.assertIn("set region usa-new-york", ctl_log)
            self.assertIn("set allowlan false", ctl_log)
            state = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertEqual(state["target"], "usa-new-york")
            self.assertEqual(state["protocol"], "wireguard")
            self.assertNotIn("desired_connected", state)

            body = b'{"server":"japan tokyo"}'
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/connect",
                    headers=[*auth, ("Content-Length", str(len(body)))],
                    body=body,
                ),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertTrue(data.get("success"))
            self.assertEqual(data.get("server"), "japan-tokyo")
            state = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertTrue(state["desired_connected"])
            self.assertEqual(state["target"], "japan-tokyo")
            self.assertEqual(state["protocol"], "wireguard")

            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/disconnect", headers=auth),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertTrue(data.get("success"))
            state = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertFalse(state["desired_connected"])
            self.assertEqual(state["target"], "japan-tokyo")
            self.assertEqual(state["protocol"], "wireguard")
        finally:
            td.cleanup()

    def test_disconnect_persists_desired_state_before_calling_ctl(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            sb["desired_state"].write_text(
                json.dumps({"desired_connected": True, "target": "smart", "protocol": "wireguard"}) + "\n",
                encoding="utf-8",
            )
            observed_file = sb["tmp"] / "desired_during_disconnect.json"
            real_ctl = sb["bin"] / "expressvpnctl"
            wrapped_ctl = sb["bin"] / "expressvpnctl.real"
            real_ctl.rename(wrapped_ctl)
            _write_exec(
                real_ctl,
                f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "disconnect" ]]; then
  cp "{sb["desired_state"]}" "{observed_file}"
fi
exec "{wrapped_ctl}" "$@"
""",
            )

            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/disconnect", headers=auth),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertTrue(data.get("success"))
            self.assertTrue(observed_file.exists(), "expected expressvpnctl disconnect to run")
            during = json.loads(observed_file.read_text(encoding="utf-8"))
            self.assertIs(during.get("desired_connected"), False)
            self.assertEqual(during.get("target"), "smart")
            self.assertEqual(during.get("protocol"), "wireguard")

            # On disconnect CLI failure, API still returns 502 with success=false
            # while desired_connected=false stays persisted to avoid reconnect race.
            observed_file.unlink()
            sb["desired_state"].write_text(
                json.dumps({"desired_connected": True, "target": "smart"}) + "\n",
                encoding="utf-8",
            )
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/disconnect", headers=auth),
                FAKE_CTL_DISCONNECT_FAIL="1",
            )
            self.assertEqual(status, 502, msg=data)
            self.assertIs(data.get("success"), False)
            self.assertTrue(data.get("message"))
            during_fail = json.loads(observed_file.read_text(encoding="utf-8"))
            self.assertIs(during_fail.get("desired_connected"), False)
            after_fail = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertIs(after_fail.get("desired_connected"), False)
        finally:
            td.cleanup()

    def test_connect_reasserts_dns_whitelist_position_ahead_of_evpn_output(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            output_file = sb["tmp"] / "iptables_output_rules"
            chain_file = sb["tmp"] / "iptables_dns_chain"
            iptables_log = sb["logs"] / "iptables.log"
            ip6tables_log = sb["logs"] / "ip6tables.log"

            _write_exec(
                sb["bin"] / "iptables",
                f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{iptables_log}"
output_file="{output_file}"
chain_file="{chain_file}"
case "${{1:-}}" in
  -S)
    if [[ "${{2:-}}" == "xvpn_dns_ip_exceptions" ]]; then
      [[ -f "$chain_file" ]] && exit 0
      exit 1
    fi
    if [[ "${{2:-}}" == "OUTPUT" ]]; then
      [[ -f "$output_file" ]] && cat "$output_file"
      exit 0
    fi
    exit 0
    ;;
  -C)
    if [[ "${{2:-}}" == "OUTPUT" && "${{3:-}}" == "-j" ]]; then
      target="${{4:-}}"
      [[ -f "$output_file" ]] && grep -Fxq -- "-j $target" "$output_file" && exit 0
      exit 1
    fi
    exit 1
    ;;
  -D)
    if [[ "${{2:-}}" == "OUTPUT" && "${{3:-}}" == "-j" ]]; then
      target="${{4:-}}"
      [[ -f "$output_file" ]] || exit 1
      python3 - "$output_file" "-j $target" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
rule = sys.argv[2]
lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line]
try:
    idx = lines.index(rule)
except ValueError:
    raise SystemExit(1)
del lines[idx]
path.write_text(("\\n".join(lines) + "\\n") if lines else "", encoding="utf-8")
PY
      exit $?
    fi
    exit 1
    ;;
  -I)
    if [[ "${{2:-}}" == "OUTPUT" ]]; then
      pos="${{3:-1}}"
      if [[ "$pos" == "-j" ]]; then
        pos=1
        target="${{4:-}}"
      else
        target="${{5:-}}"
      fi
      python3 - "$output_file" "$pos" "-j $target" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
pos = max(1, int(sys.argv[2])) - 1
rule = sys.argv[3]
lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line] if path.exists() else []
lines.insert(min(pos, len(lines)), rule)
path.write_text("\\n".join(lines) + "\\n", encoding="utf-8")
PY
      exit 0
    fi
    exit 0
    ;;
  *) exit 0 ;;
esac
""",
            )
            _write_exec(
                sb["bin"] / "ip6tables",
                f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{ip6tables_log}"
exit 0
""",
            )

            # Simulate ExpressVPN 14.4 reordering evpn.OUTPUT ahead of xvpn_dns_ip_exceptions
            # (and leaving a duplicate jump rule) on connect.
            real_ctl = sb["bin"] / "expressvpnctl"
            wrapped_ctl = sb["bin"] / "expressvpnctl.real"
            real_ctl.rename(wrapped_ctl)
            _write_exec(
                real_ctl,
                f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "connect" ]]; then
  if [[ "${{FAKE_CTL_CONNECT_FAIL:-0}}" == "1" ]]; then
    echo "simulated connect failure" >&2
    exit 1
  fi
  if [[ -n "${{FAKE_REORDER_RULES:-}}" ]]; then
    printf '%b' "$FAKE_REORDER_RULES" > "{output_file}"
  fi
fi
exec "{wrapped_ctl}" "$@"
""",
            )

            def read_output_rules() -> list[str]:
                if not output_file.exists():
                    return []
                return [line for line in output_file.read_text(encoding="utf-8").splitlines() if line]

            # Disconnect then connect with mixed IPv4 + IPv6 WHITELIST_DNS.
            chain_file.touch()
            output_file.write_text("-j xvpn_dns_ip_exceptions\n-j evpn.OUTPUT\n", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/disconnect", headers=auth),
                WHITELIST_DNS="1.1.1.1,2606:4700:4700::1111",
                FAKE_REORDER_RULES="-j evpn.OUTPUT\\n-j xvpn_dns_ip_exceptions\\n-j xvpn_dns_ip_exceptions\\n",
            )
            self.assertEqual(status, 200, msg=data)
            self.assertTrue(data.get("success"))

            body = b'{"server":"smart"}'
            status, _, data, proc = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/connect",
                    headers=[*auth, ("Content-Length", str(len(body)))],
                    body=body,
                ),
                WHITELIST_DNS="1.1.1.1,2606:4700:4700::1111",
                FAKE_REORDER_RULES="-j evpn.OUTPUT\\n-j xvpn_dns_ip_exceptions\\n-j xvpn_dns_ip_exceptions\\n",
            )
            self.assertEqual(status, 200, msg=f"{data!r} stderr={proc.stderr!r}")
            self.assertTrue(data.get("success"))
            rules = read_output_rules()
            self.assertEqual(rules, ["-j xvpn_dns_ip_exceptions", "-j evpn.OUTPUT"])
            self.assertEqual(rules.count("-j xvpn_dns_ip_exceptions"), 1)
            self.assertFalse(ip6tables_log.exists(), "ip6tables must never be called")

            # Empty WHITELIST_DNS skips iptables repositioning.
            iptables_log.write_text("", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/connect", headers=auth),
                WHITELIST_DNS="",
                FAKE_REORDER_RULES="-j evpn.OUTPUT\\n-j xvpn_dns_ip_exceptions\\n",
            )
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(read_output_rules(), ["-j evpn.OUTPUT", "-j xvpn_dns_ip_exceptions"])
            self.assertEqual(iptables_log.read_text(encoding="utf-8").strip(), "")

            # IPv6-only WHITELIST_DNS skips iptables and ip6tables.
            iptables_log.write_text("", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/connect", headers=auth),
                WHITELIST_DNS="2606:4700:4700::1111",
                FAKE_REORDER_RULES="-j evpn.OUTPUT\\n-j xvpn_dns_ip_exceptions\\n",
            )
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(read_output_rules(), ["-j evpn.OUTPUT", "-j xvpn_dns_ip_exceptions"])
            self.assertEqual(iptables_log.read_text(encoding="utf-8").strip(), "")
            self.assertFalse(ip6tables_log.exists())

            # Missing chain skips gracefully and still returns 200.
            chain_file.unlink()
            iptables_log.write_text("", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/connect", headers=auth),
                WHITELIST_DNS="1.1.1.1",
                FAKE_REORDER_RULES="-j evpn.OUTPUT\\n",
            )
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(read_output_rules(), ["-j evpn.OUTPUT"])
            self.assertNotIn("-I OUTPUT", iptables_log.read_text(encoding="utf-8"))

            # Missing iptables binary skips gracefully and still returns 200.
            chain_file.touch()
            no_iptables_path = path_without(sb, "iptables")
            (sb["bin"] / "iptables").rename(sb["tmp"] / "iptables.disabled")
            try:
                status, _, data, _ = self._run(
                    sb,
                    auth_toml,
                    build_request("POST", "/v1/connect", headers=auth),
                    WHITELIST_DNS="1.1.1.1",
                    PATH=no_iptables_path,
                    FAKE_REORDER_RULES="-j evpn.OUTPUT\\n-j xvpn_dns_ip_exceptions\\n",
                )
            finally:
                (sb["tmp"] / "iptables.disabled").rename(sb["bin"] / "iptables")
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(read_output_rules(), ["-j evpn.OUTPUT", "-j xvpn_dns_ip_exceptions"])

            # Failed connect (502) does not touch OUTPUT ordering.
            iptables_log.write_text("", encoding="utf-8")
            output_file.write_text("-j evpn.OUTPUT\n-j xvpn_dns_ip_exceptions\n", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request("POST", "/v1/connect", headers=auth),
                WHITELIST_DNS="1.1.1.1",
                FAKE_CTL_CONNECT_FAIL="1",
            )
            self.assertEqual(status, 502, msg=data)
            self.assertEqual(read_output_rules(), ["-j evpn.OUTPUT", "-j xvpn_dns_ip_exceptions"])
            self.assertEqual(iptables_log.read_text(encoding="utf-8").strip(), "")
        finally:
            td.cleanup()

    def test_connect_after_disconnect_coordinates_with_overlapping_supervisor_tick(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            state_file = sb["tmp"] / "ctl_state"
            started_file = sb["tmp"] / "connect.started"
            release_file = sb["tmp"] / "connect.release"
            fail_file = sb["tmp"] / "connect.fail"
            real_ctl = sb["bin"] / "expressvpnctl"
            wrapped_ctl = sb["bin"] / "expressvpnctl.real"
            real_ctl.rename(wrapped_ctl)
            _write_exec(
                real_ctl,
                f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "connect" ]]; then
  printf 'started\\n' > "{started_file}"
  deadline=$(( $(date +%s) + 5 ))
  while [[ ! -f "{release_file}" && $(date +%s) -lt $deadline ]]; do
    sleep 0.02
  done
  if [[ -f "{fail_file}" ]]; then
    printf '%s\\n' "$*" >> "${{FAKE_CTL_LOG:?}}"
    echo "simulated connect failure" >&2
    exit 1
  fi
  printf '%s\\n' "$*" >> "${{FAKE_CTL_LOG:?}}"
  printf 'Connected\\n' > "{state_file}"
  mkdir -p "{sb['tun_dir']}"
  exit 0
fi
exec "{wrapped_ctl}" "$@"
""",
            )

            def wait_for(predicate: Any, timeout: float = 3.0) -> bool:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if predicate():
                        return True
                    time.sleep(0.02)
                return False

            def start_request(
                path: str, body: bytes = b""
            ) -> tuple[threading.Thread, dict[str, Any]]:
                holder: dict[str, Any] = {}

                def worker() -> None:
                    headers = list(auth)
                    if body:
                        headers.append(("Content-Length", str(len(body))))
                    req = build_request("POST", path, headers=headers, body=body)
                    status, _, data, proc = self._run(
                        sb,
                        auth_toml,
                        req,
                        FAKE_DISCONNECT_SETS_STATE="1",
                    )
                    holder["status"] = status
                    holder["data"] = data
                    holder["stderr"] = proc.stderr.decode(errors="replace")

                thread = threading.Thread(target=worker)
                thread.start()
                return thread, holder

            # Case 1: Success path — connect after disconnect must not be torn down
            # by an overlapping supervisor tick while desired_connected is still false.
            sb["desired_state"].write_text(
                json.dumps({"desired_connected": False, "target": "smart"}) + "\n",
                encoding="utf-8",
            )
            state_file.write_text("Disconnected\n", encoding="utf-8")
            sb["ctl_log"].write_text("", encoding="utf-8")
            connect_body = b'{"server":"japan tokyo"}'
            t_conn, r_conn = start_request("/v1/connect", connect_body)
            self.assertTrue(wait_for(started_file.exists), "connect did not start")

            sup_env = self._env(sb, auth_toml, FAKE_DISCONNECT_SETS_STATE="1")
            with mock.patch.dict(os.environ, sup_env, clear=True), mock.patch.object(
                supervisor, "SYS_NET_DIR", str(sb["tun_dir"].parent)
            ), mock.patch.object(
                supervisor, "RUNTIME_STATE_DIR", str(sb["state_dir"])
            ), mock.patch.object(
                supervisor, "FAILURE_FLAG_PATH", str(sb["failure_flag"])
            ):
                runtime = supervisor.ExpressVPNRuntime()
                runtime.desired_connected = False
                runtime.supervise_connection_once()
                self.assertTrue(runtime._control_op_deferred)
                runtime._enforce_disconnected()
                self.assertTrue(runtime._control_op_deferred)
                self.assertNotIn("disconnect", sb["ctl_log"].read_text(encoding="utf-8"))

                release_file.write_text("go\n", encoding="utf-8")
                t_conn.join(timeout=5)
                self.assertFalse(t_conn.is_alive())
                self.assertEqual(r_conn["status"], 200, msg=r_conn)
                self.assertIs(r_conn["data"].get("success"), True)
                self.assertEqual(r_conn["data"].get("server"), "japan-tokyo")
                ds = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
                self.assertIs(ds.get("desired_connected"), True)
                self.assertEqual(ds.get("target"), "japan-tokyo")

                # Subsequent tick sees desired_connected=true and keeps tunnel up.
                runtime.supervise_connection_once()
                self.assertFalse(runtime._control_op_deferred)
                self.assertTrue(runtime.desired_connected)
                self.assertTrue(runtime.last_connected)
                self.assertEqual(state_file.read_text(encoding="utf-8").strip(), "Connected")
                self.assertNotIn("disconnect", sb["ctl_log"].read_text(encoding="utf-8"))

            # Case 2: Failure (502) path — overlapping supervisor tick defers and
            # desired_connected remains false after the failed connect returns.
            started_file.unlink()
            release_file.unlink()
            fail_file.write_text("fail\n", encoding="utf-8")
            sb["desired_state"].write_text(
                json.dumps({"desired_connected": False, "target": "smart"}) + "\n",
                encoding="utf-8",
            )
            state_file.write_text("Disconnected\n", encoding="utf-8")
            if sb["tun_dir"].exists():
                sb["tun_dir"].rmdir()
            sb["ctl_log"].write_text("", encoding="utf-8")
            t_fail, r_fail = start_request("/v1/connect", b'{"server":"usa ny"}')
            self.assertTrue(wait_for(started_file.exists), "failing connect did not start")

            with mock.patch.dict(os.environ, sup_env, clear=True), mock.patch.object(
                supervisor, "SYS_NET_DIR", str(sb["tun_dir"].parent)
            ), mock.patch.object(
                supervisor, "RUNTIME_STATE_DIR", str(sb["state_dir"])
            ), mock.patch.object(
                supervisor, "FAILURE_FLAG_PATH", str(sb["failure_flag"])
            ):
                runtime = supervisor.ExpressVPNRuntime()
                runtime.desired_connected = False
                runtime.supervise_connection_once()
                self.assertTrue(runtime._control_op_deferred)

                release_file.write_text("go\n", encoding="utf-8")
                t_fail.join(timeout=5)
                self.assertFalse(t_fail.is_alive())
                self.assertEqual(r_fail["status"], 502, msg=r_fail)
                self.assertIs(r_fail["data"].get("success"), False)
                ds = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
                self.assertIs(ds.get("desired_connected"), False)
                self.assertEqual(ds.get("target"), "smart")

                runtime.supervise_connection_once()
                self.assertFalse(runtime._control_op_deferred)
                self.assertFalse(runtime.desired_connected)
                self.assertEqual(state_file.read_text(encoding="utf-8").strip(), "Disconnected")

            # Case 3: Concurrent disconnect issued while connect is in flight
            # waits for the control lock and wins without being overwritten.
            fail_file.unlink()
            started_file.unlink()
            release_file.unlink()
            sb["ctl_log"].write_text("", encoding="utf-8")
            t_conn2, r_conn2 = start_request("/v1/connect", b'{"server":"japan tokyo"}')
            self.assertTrue(wait_for(started_file.exists), "second connect did not start")
            t_disc, r_disc = start_request("/v1/disconnect")
            time.sleep(0.15)
            self.assertNotIn("disconnect", sb["ctl_log"].read_text(encoding="utf-8"))

            release_file.write_text("go\n", encoding="utf-8")
            t_conn2.join(timeout=5)
            t_disc.join(timeout=5)
            self.assertFalse(t_conn2.is_alive())
            self.assertFalse(t_disc.is_alive())
            self.assertEqual(r_conn2["status"], 200, msg=r_conn2)
            self.assertEqual(r_disc["status"], 200, msg=r_disc)
            ctl_lines = sb["ctl_log"].read_text(encoding="utf-8").splitlines()
            self.assertIn("connect japan-tokyo", ctl_lines)
            self.assertIn("disconnect", ctl_lines)
            self.assertGreater(ctl_lines.index("disconnect"), ctl_lines.index("connect japan-tokyo"))
            ds_final = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertIs(ds_final.get("desired_connected"), False)
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), "Disconnected")
        finally:
            td.cleanup()

    def test_settings_prevalidates_all_fields_before_applying(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            initial_state = json.dumps(
                {
                    "desired_connected": True,
                    "protocol": "lightwayudp",
                    "target": "germany-frankfurt-1",
                    "updated_at": 100.0,
                },
                sort_keys=True,
            ) + "\n"
            sb["desired_state"].write_text(initial_state, encoding="utf-8")

            invalid_cases = (
                (
                    "invalid allow_lan string with protocol and region",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":"maybe"}',
                    "allow_lan must be true or false",
                ),
                (
                    "invalid allow_lan empty string with protocol and region",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":""}',
                    "allow_lan must be true or false",
                ),
                (
                    "invalid allow_lan null with protocol and region",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":null}',
                    "allow_lan must be true or false",
                ),
                (
                    "invalid allow_lan integer with protocol and region",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":1}',
                    "allow_lan must be true or false",
                ),
                (
                    "invalid allow_lan trailing newline",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":"true\\n"}',
                    "allow_lan must be true or false",
                ),
                (
                    "invalid protocol with region and allow_lan",
                    b'{"protocol":"bogus","region":"usa new york","allow_lan":true}',
                    "Unsupported protocol: bogus",
                ),
                (
                    "invalid protocol trailing newline",
                    b'{"protocol":"wireguard\\n","region":"usa new york","allow_lan":true}',
                    "Invalid protocol value",
                ),
                (
                    "invalid region newline with protocol and allow_lan",
                    b'{"protocol":"wireguard","region":"usa\\nnew york","allow_lan":true}',
                    "Invalid region value",
                ),
                (
                    "valid allow_lan false with invalid second protocol field",
                    b'{"allow_lan":false,"protocol":"bogus"}',
                    "Unsupported protocol: bogus",
                ),
                (
                    "valid protocol with invalid second allow_lan field",
                    b'{"protocol":"wireguard","allow_lan":"maybe"}',
                    "allow_lan must be true or false",
                ),
            )
            for name, body, expected_error in invalid_cases:
                with self.subTest(name=name):
                    sb["ctl_log"].write_text("", encoding="utf-8")
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request(
                            "POST",
                            "/v1/vpn/settings",
                            headers=[*auth, ("Content-Length", str(len(body)))],
                            body=body,
                        ),
                    )
                    self.assertEqual(status, 400, msg=f"{name}: {data!r}")
                    self.assertIs(data.get("success"), False)
                    self.assertEqual(data.get("error"), expected_error)
                    ctl_lines = [
                        line for line in sb["ctl_log"].read_text(encoding="utf-8").splitlines() if line.strip()
                    ]
                    set_calls = [line for line in ctl_lines if line.startswith("set ")]
                    self.assertEqual(set_calls, [], msg=f"{name}: unexpected ctl set calls: {ctl_lines!r}")
                    self.assertEqual(
                        sb["desired_state"].read_text(encoding="utf-8"),
                        initial_state,
                        msg=f"{name}: desired-state.json was modified",
                    )

            # Valid multi-field request (including case-insensitive string allow_lan) still succeeds.
            sb["ctl_log"].write_text("", encoding="utf-8")
            valid_body = b'{"protocol":"OpenVPNUDP","region":"japan tokyo","allow_lan":"TRUE"}'
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/vpn/settings",
                    headers=[*auth, ("Content-Length", str(len(valid_body)))],
                    body=valid_body,
                ),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertIs(data.get("success"), True)
            self.assertEqual(data.get("applied"), ["protocol", "region", "allow_lan"])
            self.assertEqual(data.get("region"), "japan-tokyo")
            ctl_log = sb["ctl_log"].read_text(encoding="utf-8")
            self.assertIn("set protocol openvpnudp", ctl_log)
            self.assertIn("set region japan-tokyo", ctl_log)
            self.assertIn("set allowlan true", ctl_log)
            state = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertTrue(state["desired_connected"])
            self.assertEqual(state["protocol"], "openvpnudp")
            self.assertEqual(state["target"], "japan-tokyo")
        finally:
            td.cleanup()

    def test_settings_allow_lan_false_and_partial_update_semantics(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            initial_state = json.dumps(
                {
                    "desired_connected": True,
                    "protocol": "lightwayudp",
                    "target": "germany-frankfurt-1",
                    "updated_at": 100.0,
                },
                sort_keys=True,
            ) + "\n"
            sb["desired_state"].write_text(initial_state, encoding="utf-8")

            for name, body, expected_allow_lan in (
                ("boolean false", b'{"allow_lan":false}', "false"),
                ("string false", b'{"allow_lan":"FALSE"}', "false"),
                ("boolean true", b'{"allow_lan":true}', "true"),
            ):
                with self.subTest(name=name):
                    sb["ctl_log"].write_text("", encoding="utf-8")
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request(
                            "POST",
                            "/v1/vpn/settings",
                            headers=[*auth, ("Content-Length", str(len(body)))],
                            body=body,
                        ),
                    )
                    self.assertEqual(status, 200, msg=f"{name}: {data!r}")
                    self.assertIs(data.get("success"), True)
                    self.assertEqual(data.get("applied"), ["allow_lan"])
                    self.assertEqual(data.get("region"), "")
                    ctl_lines = [
                        line for line in sb["ctl_log"].read_text(encoding="utf-8").splitlines() if line.strip()
                    ]
                    self.assertEqual(ctl_lines, [f"set allowlan {expected_allow_lan}"])
                    self.assertEqual(sb["desired_state"].read_text(encoding="utf-8"), initial_state)

            # Omitted fields, null/empty protocol or region, and unknown keys leave other settings untouched.
            sb["ctl_log"].write_text("", encoding="utf-8")
            body = b'{"protocol":"wireguard","region":null,"unknown":"ignored"}'
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/vpn/settings",
                    headers=[*auth, ("Content-Length", str(len(body)))],
                    body=body,
                ),
            )
            self.assertEqual(status, 200, msg=data)
            self.assertEqual(data, {"success": True, "applied": ["protocol"], "region": ""})
            ctl_lines = [line for line in sb["ctl_log"].read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(ctl_lines, ["set protocol wireguard"])
            state = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertTrue(state["desired_connected"])
            self.assertEqual(state["protocol"], "wireguard")
            self.assertEqual(state["target"], "germany-frankfurt-1")

            # Unknown keys only are rejected as no supported settings.
            sb["ctl_log"].write_text("", encoding="utf-8")
            body = b'{"unknown":"ignored"}'
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/vpn/settings",
                    headers=[*auth, ("Content-Length", str(len(body)))],
                    body=body,
                ),
            )
            self.assertEqual(status, 400, msg=data)
            self.assertIs(data.get("success"), False)
            self.assertEqual(data.get("error"), "No supported settings provided")
            self.assertEqual(sb["ctl_log"].read_text(encoding="utf-8"), "")
        finally:
            td.cleanup()

    def test_settings_command_failures_propagate_500_and_partial_state(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            real_ctl = sb["bin"] / "expressvpnctl"
            fail_bin = sb["tmp"] / "fail-ctl-bin"
            fail_bin.mkdir()
            _write_exec(
                fail_bin / "expressvpnctl",
                f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "set" ]]; then
  field="${{2:-}}"
  case ",${{FAKE_CTL_SET_FAIL:-}}," in
    *,"${{field}}",*)
      printf '%s\\n' "$*" >> "${{FAKE_CTL_LOG:?}}"
      echo "failed to set ${{field}}" >&2
      exit 1
      ;;
  esac
fi
exec "{real_ctl}" "$@"
""",
            )
            base_path = f"{fail_bin}:{self._env(sb, auth_toml)['PATH']}"

            cases = (
                (
                    "single allow_lan false failure",
                    b'{"allow_lan":false}',
                    "allowlan",
                    ["allow_lan"],
                    [],
                    "lightwayudp",
                    "germany-frankfurt-1",
                ),
                (
                    "protocol failure keeps prior desired protocol and applies others",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":false}',
                    "protocol",
                    ["protocol"],
                    ["region", "allow_lan"],
                    "lightwayudp",
                    "usa-new-york",
                ),
                (
                    "region failure keeps prior desired target and applies others",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":false}',
                    "region",
                    ["region"],
                    ["protocol", "allow_lan"],
                    "wireguard",
                    "germany-frankfurt-1",
                ),
                (
                    "allow_lan failure still records applied protocol and region",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":false}',
                    "allowlan",
                    ["allow_lan"],
                    ["protocol", "region"],
                    "wireguard",
                    "usa-new-york",
                ),
                (
                    "all settings fail leaves desired state unchanged",
                    b'{"protocol":"wireguard","region":"usa new york","allow_lan":false}',
                    "protocol,region,allowlan",
                    ["protocol", "region", "allow_lan"],
                    [],
                    "lightwayudp",
                    "germany-frankfurt-1",
                ),
            )
            for name, body, fail_fields, expected_errors, expected_applied, exp_proto, exp_target in cases:
                with self.subTest(name=name):
                    initial_state = json.dumps(
                        {
                            "desired_connected": True,
                            "protocol": "lightwayudp",
                            "target": "germany-frankfurt-1",
                            "updated_at": 100.0,
                        },
                        sort_keys=True,
                    ) + "\n"
                    sb["desired_state"].write_text(initial_state, encoding="utf-8")
                    sb["ctl_log"].write_text("", encoding="utf-8")
                    status, _, data, _ = self._run(
                        sb,
                        auth_toml,
                        build_request(
                            "POST",
                            "/v1/vpn/settings",
                            headers=[*auth, ("Content-Length", str(len(body)))],
                            body=body,
                        ),
                        PATH=base_path,
                        FAKE_CTL_SET_FAIL=fail_fields,
                    )
                    self.assertEqual(status, 500, msg=f"{name}: {data!r}")
                    self.assertIs(data.get("success"), False)
                    self.assertEqual(data.get("errors"), expected_errors)
                    self.assertEqual(data.get("applied"), expected_applied)
                    state = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
                    self.assertTrue(state["desired_connected"])
                    self.assertEqual(state["protocol"], exp_proto)
                    self.assertEqual(state["target"], exp_target)
                    if exp_proto == "lightwayudp" and exp_target == "germany-frankfurt-1":
                        self.assertEqual(sb["desired_state"].read_text(encoding="utf-8"), initial_state)
        finally:
            td.cleanup()

    def test_jq_extraction_failure_returns_500_not_misleading_200(self) -> None:
        import shutil

        td, sb, auth_toml = self._stage()
        try:
            auth = auth_headers()
            real_jq = shutil.which("jq")
            self.assertIsNotNone(real_jq, "jq is required for control API tests")
            fail_bin = sb["tmp"] / "fail-jq-bin"
            fail_bin.mkdir()
            _write_exec(
                fail_bin / "jq",
                f"""#!/usr/bin/env bash
for arg in "$@"; do
  if [[ -n "${{FAKE_JQ_FAIL_SUBSTR:-}}" && "$arg" == *"${{FAKE_JQ_FAIL_SUBSTR}}"* ]]; then
    echo "simulated jq failure" >&2
    exit 2
  fi
done
exec "{real_jq}" "$@"
""",
            )
            env_path = f"{fail_bin}:{self._env(sb, auth_toml)['PATH']}"
            initial_state = json.dumps(
                {
                    "desired_connected": True,
                    "protocol": "lightwayudp",
                    "target": "germany-frankfurt-1",
                    "updated_at": 100.0,
                },
                sort_keys=True,
            ) + "\n"
            sb["desired_state"].write_text(initial_state, encoding="utf-8")

            settings_body = b'{"protocol":"wireguard","allow_lan":false}'
            sb["ctl_log"].write_text("", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/vpn/settings",
                    headers=[*auth, ("Content-Length", str(len(settings_body)))],
                    body=settings_body,
                ),
                PATH=env_path,
                FAKE_JQ_FAIL_SUBSTR='if has("allow_lan")',
            )
            self.assertEqual(status, 500, msg=data)
            self.assertIs(data.get("success"), False)
            self.assertTrue(data.get("error"))
            self.assertEqual(sb["ctl_log"].read_text(encoding="utf-8"), "")
            self.assertEqual(sb["desired_state"].read_text(encoding="utf-8"), initial_state)

            connect_body = b'{"server":"japan tokyo"}'
            sb["ctl_log"].write_text("", encoding="utf-8")
            status, _, data, _ = self._run(
                sb,
                auth_toml,
                build_request(
                    "POST",
                    "/v1/connect",
                    headers=[*auth, ("Content-Length", str(len(connect_body)))],
                    body=connect_body,
                ),
                PATH=env_path,
                FAKE_JQ_FAIL_SUBSTR='if (.server | type) == "string"',
            )
            self.assertEqual(status, 500, msg=data)
            self.assertTrue(data.get("error"))
            self.assertEqual(sb["ctl_log"].read_text(encoding="utf-8"), "")
            self.assertEqual(sb["desired_state"].read_text(encoding="utf-8"), initial_state)
        finally:
            td.cleanup()

    def test_concurrent_requests_and_desired_state_updates_are_safe(self) -> None:
        td, sb, auth_toml = self._stage()
        try:
            env = self._env(sb, auth_toml)
            auth = auth_headers()

            def call(request: bytes) -> tuple[int, Any]:
                proc = subprocess.run(
                    ["bash", str(sb["expressvpn"] / "control-server.sh"), "--handle"],
                    input=request,
                    env=env,
                    capture_output=True,
                    timeout=15,
                )
                status, _, data = parse_response(proc.stdout)
                return status, data

            requests: list[bytes] = []
            for _ in range(10):
                requests.append(build_request("GET", "/v1/health", headers=auth))
                protocol_body = b'{"protocol":"wireguard"}'
                requests.append(
                    build_request(
                        "POST",
                        "/v1/vpn/settings",
                        headers=[*auth, ("Content-Length", str(len(protocol_body)))],
                        body=protocol_body,
                    )
                )
                region_body = b'{"region":"usa new york"}'
                requests.append(
                    build_request(
                        "POST",
                        "/v1/vpn/settings",
                        headers=[*auth, ("Content-Length", str(len(region_body)))],
                        body=region_body,
                    )
                )
            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(call, requests))
            for status, data in results:
                self.assertEqual(status, 200, msg=data)

            state = json.loads(sb["desired_state"].read_text(encoding="utf-8"))
            self.assertEqual(state.get("protocol"), "wireguard")
            self.assertEqual(state.get("target"), "usa-new-york")
            # No leftover temporary files from atomic/locked writes.
            leftovers = [
                path
                for path in sb["state_dir"].glob(".desired-state.json.*")
                if path.name != ".desired-state.json.lock"
            ]
            self.assertEqual(leftovers, [])
        finally:
            td.cleanup()


if __name__ == "__main__":
    unittest.main()
