#!/usr/bin/env python3
"""Credential-free checks that README/example docs match runtime behavior.

Verifies Dockerfile env vars are documented, example auth config is valid and
covers the documented control endpoints, metrics docs include every exported
metric, migration/healthcheck notes are present, and no obvious real secrets
were committed in docs/examples.
"""

from __future__ import annotations

import pathlib
import re
import unittest

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
README = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
EXAMPLE_CONFIG = REPO_ROOT / "example" / "config.toml.example"
DOCKERFILE = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
METRICS_CGI = (REPO_ROOT / "files" / "metrics.cgi").read_text(encoding="utf-8")


def dockerfile_env_keys() -> set[str]:
    keys: set[str] = set()
    match = re.search(r"^ENV\s+(.*?)(?=^\S|\Z)", DOCKERFILE, flags=re.MULTILINE | re.DOTALL)
    assert match, "Dockerfile ENV block not found"
    block = match.group(1).replace("\\\n", " ")
    for token in re.finditer(r"([A-Z][A-Z0-9_]*)=\"[^\"]*\"", block):
        keys.add(token.group(1))
    return keys


def documented_endpoints() -> set[str]:
    section = README.split("### Endpoints", 1)[1].split("### Request and error behavior", 1)[0]
    endpoints = set()
    for line in section.splitlines():
        match = re.match(r"^\|\s*(GET|POST|PUT|DELETE)\s*\|\s*(/\S+)\s*\|", line)
        if match:
            endpoints.add(f"{match.group(1)} {match.group(2)}")
    assert endpoints, "no endpoints parsed from README endpoint table"
    return endpoints


def example_admin_routes() -> set[str]:
    data = tomllib.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    roles = data.get("roles")
    assert isinstance(roles, list) and roles, "example config must define roles"
    admin = next((role for role in roles if role.get("name") == "admin"), None)
    assert isinstance(admin, dict), "example config must define admin role"
    routes = admin.get("routes")
    assert isinstance(routes, list) and routes, "admin role must list routes"
    return set(routes)


class DocsAlignmentTests(unittest.TestCase):
    def test_dockerfile_env_vars_are_documented(self) -> None:
        keys = dockerfile_env_keys()
        self.assertGreaterEqual(len(keys), 20)
        missing = sorted(key for key in keys if f"`{key}`" not in README and f"| {key} |" not in README)
        self.assertEqual(missing, [], f"Dockerfile ENV vars missing from README: {missing}")

    def test_example_config_is_valid_and_covers_documented_endpoints(self) -> None:
        data = tomllib.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        for role in data["roles"]:
            auth = str(role.get("auth", "")).lower()
            self.assertIn(auth, {"basic", "api_key", "apikey", "none"})
            if auth == "basic":
                self.assertTrue(role.get("username") and role.get("password"))
            elif auth in {"api_key", "apikey"}:
                self.assertTrue(role.get("api_key") or role.get("apikey"))
        missing = sorted(documented_endpoints() - example_admin_routes())
        self.assertEqual(missing, [], f"documented endpoints missing from example admin routes: {missing}")

    def test_metrics_docs_list_every_exported_metric(self) -> None:
        metric_names = set(re.findall(r"expressvpn_[a-z0-9_]+", METRICS_CGI))
        self.assertGreaterEqual(len(metric_names), 20)
        missing = sorted(name for name in metric_names if name not in README)
        self.assertEqual(missing, [], f"metrics emitted by metrics.cgi missing from README: {missing}")
        for phrase in (
            "expressvpn_network_rx_bytes_per_second",
            "expressvpn_network_tx_bytes_per_second",
            "`/metrics`",
            "configured path",
            "must be an absolute path ending in `.cgi`",
        ):
            self.assertIn(phrase, README)

    def test_security_migration_and_healthcheck_notes_present(self) -> None:
        for phrase in (
            "Security fixes and migration notes",
            "CONTROL_AUTH_TYPE=none",
            "fails closed",
            "reconnect-failure.flag",
            "`DDNS` takes precedence over `IP`",
            "omits the Authorization header",
            "CLEANUP",
        ):
            self.assertIn(phrase, README)

    def test_dnsleak_docs_use_bundled_script_not_remote_pipe(self) -> None:
        self.assertTrue((REPO_ROOT / "files" / "dnsleaktest.sh").is_file())
        self.assertIn("docker exec expressvpn bash /expressvpn/dnsleaktest.sh", README)
        remote_pipe = re.compile(
            r"(curl|wget)\s+[^\n|]*https?://[^\n|]*\|[ \t]*(ba)?sh\b",
            re.IGNORECASE,
        )
        checked = [REPO_ROOT / "README.md"]
        checked.extend(sorted((REPO_ROOT / "docs").glob("*.md")))
        checked.extend(sorted((REPO_ROOT / "docs").glob("**/*.md")))
        seen: set[pathlib.Path] = set()
        for path in checked:
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "raw.githubusercontent.com/macvk/dnsleaktest",
                text,
                f"moving-branch dnsleaktest URL referenced in {path}",
            )
            self.assertNotIn(
                "refs/heads/master",
                text,
                f"moving master branch ref referenced in {path}",
            )
            self.assertNotIn(
                "refs/heads/main",
                text,
                f"moving main branch ref referenced in {path}",
            )
            self.assertIsNone(
                remote_pipe.search(text),
                f"remote pipe-to-shell command found in {path}",
            )

    def test_ipv6_and_shared_netns_dns_scope_documented(self) -> None:
        for phrase in (
            "IPv6 and shared network namespace scope",
            "IPv4 DNS whitelist only",
            "IPv6 DNS whitelisting is not managed or guaranteed",
            "does not configure `ip6tables`",
            "must be configured to use this container's resolver from `/etc/resolv.conf`",
            "no IPv6 leak-protection guarantee",
            "docs/live-acceptance.md",
        ):
            self.assertIn(phrase, README)

        live_acceptance = (REPO_ROOT / "docs" / "live-acceptance.md").read_text(encoding="utf-8")
        for phrase in (
            "WHITELIST_DNS",
            "IPv4 `iptables` rules",
            "no `ip6tables` rules",
            "--net=container:...",
            "does not guarantee IPv6 leak protection",
        ):
            self.assertIn(phrase, live_acceptance)

    def test_no_obvious_secrets_in_docs_or_examples(self) -> None:
        secret_patterns = (
            re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
            re.compile(r"AKIA[0-9A-Z]{16}"),
            re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
            re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
            re.compile(r"sk-[A-Za-z0-9]{20,}"),
        )
        checked = [REPO_ROOT / "README.md", EXAMPLE_CONFIG]
        checked.extend(sorted((REPO_ROOT / "docs").glob("*.md")))
        checked.extend(sorted((REPO_ROOT / "docs").glob("**/*.md")))
        seen: set[pathlib.Path] = set()
        for path in checked:
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            text = path.read_text(encoding="utf-8")
            for pattern in secret_patterns:
                self.assertIsNone(
                    pattern.search(text),
                    f"possible secret matching {pattern.pattern} in {path}",
                )


if __name__ == "__main__":
    unittest.main()
