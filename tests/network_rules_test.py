#!/usr/bin/env python3
"""Credential-free network rule tests for files/supervisor.py.

Uses fake ip/iptables/expressvpnctl commands in a temporary PATH. No live
network interfaces, firewall rules, credentials, or Internet access are needed.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FILES_DIR = REPO_ROOT / "files"

sys.path.insert(0, str(FILES_DIR))
import supervisor  # noqa: E402


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


class NetworkRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="evpn-netrules-")
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.bin_dir = self.tmp / "bin"
        self.expressvpn_dir = self.tmp / "expressvpn"
        self.net_dir = self.tmp / "sys/class/net"
        self.state_dir = self.tmp / "tmp/expressvpn"
        self.logs_dir = self.tmp / "logs"
        for directory in (
            self.bin_dir,
            self.expressvpn_dir,
            self.net_dir,
            self.state_dir,
            self.logs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self.iptables_log = self.logs_dir / "iptables.log"
        self.ip6tables_log = self.logs_dir / "ip6tables.log"
        self.chain_file = self.logs_dir / "iptables_chain"
        self.attached_file = self.logs_dir / "iptables_attached"
        self.rules_file = Path(f"{self.chain_file}.rules")
        self.chain_file.touch()
        self.rules_file.touch()
        self.ip_log = self.logs_dir / "ip.log"
        self.ctl_log = self.logs_dir / "ctl.log"
        self.uname_log = self.logs_dir / "uname.log"
        self.ctl_state = self.tmp / "ctl_state"
        self.ctl_state.write_text("Disconnected\n", encoding="utf-8")

        _write_exec(
            self.bin_dir / "iptables",
            """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_IPTABLES_LOG:?}"
rules_file="${FAKE_IPTABLES_CHAIN_FILE:?}.rules"
case "${1:-}" in
  -S)
    if [[ "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
      [[ -f "${FAKE_IPTABLES_CHAIN_FILE:?}" ]] && exit 0
      exit 1
    fi
    exit 0
    ;;
  -N)
    if [[ "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
      touch "${FAKE_IPTABLES_CHAIN_FILE:?}"
      : >"$rules_file"
    fi
    exit 0
    ;;
  -C)
    if [[ "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
      chain="$2"
      shift 2
      if [[ -f "$rules_file" ]] && grep -Fxq -- "$chain $*" "$rules_file"; then
        exit 0
      fi
      exit 1
    fi
    if [[ "${2:-}" == "OUTPUT" && "${3:-}" == "-j" ]]; then
      [[ -f "${FAKE_IPTABLES_ATTACHED_FILE:?}" ]] && exit 0
      exit 1
    fi
    exit 1
    ;;
  -A)
    if [[ "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
      chain="$2"
      shift 2
      printf '%s %s\\n' "$chain" "$*" >>"$rules_file"
      exit 0
    fi
    exit 0
    ;;
  -I)
    if [[ "${2:-}" == "OUTPUT" ]]; then
      touch "${FAKE_IPTABLES_ATTACHED_FILE:?}"
    fi
    exit 0
    ;;
  -D)
    if [[ "${2:-}" == "OUTPUT" ]]; then
      rm -f "${FAKE_IPTABLES_ATTACHED_FILE:?}"
    fi
    exit 0
    ;;
  *) exit 0 ;;
esac
""",
        )

        _write_exec(
            self.bin_dir / "ip6tables",
            """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_IP6TABLES_LOG:?}"
exit 0
""",
        )

        _write_exec(
            self.bin_dir / "ip",
            """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_IP_LOG:?}"
if [[ "${1:-}" == "route" && "${2:-}" == "show" && "${3:-}" == "default" ]]; then
  printf '%s' "${FAKE_IP_DEFAULT-default via 172.17.0.1 dev eth0
}"
fi
exit 0
""",
        )

        _write_exec(
            self.bin_dir / "expressvpnctl",
            """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_CTL_LOG:?}"
case "${1:-}" in
  --timeout) shift 2 ;;
esac
case "${1:-}" in
  get)
    if [[ "${2:-}" == "connectionstate" ]]; then
      cat "${FAKE_CTL_STATE_FILE:?}"
    fi
    exit 0
    ;;
  connect)
    if [[ "${FAKE_CTL_CONNECT_FAIL:-0}" == "1" ]]; then
      echo "connect failed" >&2
      exit 1
    fi
    printf 'Connected\\n' > "${FAKE_CTL_STATE_FILE:?}"
    exit 0
    ;;
  *) exit 0 ;;
esac
""",
        )

        _write_exec(
            self.expressvpn_dir / "uname.sh",
            """#!/usr/bin/env bash
printf 'called\\n' >> "${FAKE_UNAME_LOG:?}"
exit 0
""",
        )

        self.base_env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "FAKE_IPTABLES_LOG": str(self.iptables_log),
            "FAKE_IP6TABLES_LOG": str(self.ip6tables_log),
            "FAKE_IPTABLES_CHAIN_FILE": str(self.chain_file),
            "FAKE_IPTABLES_ATTACHED_FILE": str(self.attached_file),
            "FAKE_IP_LOG": str(self.ip_log),
            "FAKE_CTL_LOG": str(self.ctl_log),
            "FAKE_CTL_STATE_FILE": str(self.ctl_state),
            "FAKE_UNAME_LOG": str(self.uname_log),
            "NETWORK": "on",
            "ALLOW_LAN": "true",
            "WHITELIST_DNS": "",
            "LAN_CIDR": "",
        }

    @contextlib.contextmanager
    def runtime_env(self, **extra: str) -> Any:
        env = os.environ.copy()
        env.update(self.base_env)
        env.update(extra)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
            supervisor, "SYS_NET_DIR", str(self.net_dir)
        ), mock.patch.object(
            supervisor, "EXPRESSVPN_DIR", str(self.expressvpn_dir)
        ), mock.patch.object(
            supervisor, "RUNTIME_STATE_DIR", str(self.state_dir)
        ), mock.patch.object(
            supervisor,
            "FAILURE_FLAG_PATH",
            str(self.state_dir / "reconnect-failure.flag"),
        ):
            yield supervisor.ExpressVPNRuntime()

    def test_dns_whitelist_adds_udp_and_tcp_rules_idempotently(self) -> None:
        with self.runtime_env(WHITELIST_DNS="1.1.1.1, 9.9.9.9") as runtime:
            runtime.apply_dns_whitelist()
            runtime.apply_dns_whitelist()

        rules = [line for line in self.rules_file.read_text(encoding="utf-8").splitlines() if line]
        expected = {
            f"xvpn_dns_ip_exceptions -d {addr}/32 -p {proto} -m {proto} --dport 53 -j ACCEPT"
            for addr in ("1.1.1.1", "9.9.9.9")
            for proto in ("udp", "tcp")
        }
        self.assertEqual(set(rules), expected)
        self.assertEqual(len(rules), 4)
        self.assertTrue(self.attached_file.exists())

        log = self.iptables_log.read_text(encoding="utf-8")
        append_lines = [line for line in log.splitlines() if line.startswith("-A xvpn_dns_ip_exceptions ")]
        self.assertEqual(len(append_lines), 4)
        self.assertIn(
            "-C xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p udp -m udp --dport 53 -j ACCEPT",
            log,
        )
        self.assertIn(
            "-C xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p tcp -m tcp --dport 53 -j ACCEPT",
            log,
        )
        self.assertFalse(self.ip6tables_log.exists())

    def test_dns_whitelist_is_ipv4_only_and_skips_ipv6_addresses(self) -> None:
        with self.runtime_env(
            WHITELIST_DNS="1.1.1.1, 2606:4700:4700::1111, 2001:db8::53"
        ) as runtime:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runtime.apply_dns_whitelist()

        output = out.getvalue()
        self.assertIn("Skipping IPv6 DNS whitelist address 2606:4700:4700::1111", output)
        self.assertIn("Skipping IPv6 DNS whitelist address 2001:db8::53", output)
        self.assertIn("IPv4 iptables rules only", output)

        rules = [line for line in self.rules_file.read_text(encoding="utf-8").splitlines() if line]
        expected = {
            f"xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p {proto} -m {proto} --dport 53 -j ACCEPT"
            for proto in ("udp", "tcp")
        }
        self.assertEqual(set(rules), expected)

        log = self.iptables_log.read_text(encoding="utf-8")
        self.assertNotIn("2606:4700:4700::1111", log)
        self.assertNotIn("2001:db8::53", log)
        self.assertFalse(self.ip6tables_log.exists())

        # IPv6-only WHITELIST_DNS adds no new rules and does not invoke ip6tables.
        self.rules_file.write_text("", encoding="utf-8")
        self.iptables_log.write_text("", encoding="utf-8")
        with self.runtime_env(WHITELIST_DNS="2606:4700:4700::1111") as runtime:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runtime.apply_dns_whitelist()
        self.assertEqual(self.rules_file.read_text(encoding="utf-8").strip(), "")
        self.assertIn("Skipping IPv6 DNS whitelist address 2606:4700:4700::1111", out.getvalue())
        self.assertFalse(self.ip6tables_log.exists())

    def test_lan_routes_reapply_and_fallbacks_are_graceful(self) -> None:
        with self.runtime_env(LAN_CIDR="192.168.55.0/24,10.20.0.0/16") as runtime:
            runtime.apply_lan_routes()
            runtime.apply_lan_routes()

        ip_log = self.ip_log.read_text(encoding="utf-8")
        self.assertEqual(ip_log.count("route replace 192.168.55.0/24 via 172.17.0.1 dev eth0"), 2)
        self.assertEqual(ip_log.count("route replace 10.20.0.0/16 via 172.17.0.1 dev eth0"), 2)
        self.assertNotIn("route add", ip_log)

        with self.runtime_env(LAN_CIDR="192.168.55.0/24", FAKE_IP_DEFAULT="") as runtime:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runtime.apply_lan_routes()
            self.assertIn("Unable to determine default gateway for LAN routes.", out.getvalue())

        with self.runtime_env(
            LAN_CIDR="192.168.55.0/24", FAKE_IP_DEFAULT="default via 172.17.0.1\n"
        ) as runtime:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runtime.apply_lan_routes()
            self.assertIn("Unable to determine default network interface for LAN routes.", out.getvalue())

        empty_bin = self.tmp / "empty_bin"
        empty_bin.mkdir()
        with self.runtime_env(LAN_CIDR="192.168.55.0/24", PATH=str(empty_bin)) as runtime:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runtime.apply_lan_routes()
            self.assertIn("Unable to determine default gateway for LAN routes.", out.getvalue())

        with self.runtime_env(WHITELIST_DNS="1.1.1.1", PATH=str(empty_bin)) as runtime:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runtime.apply_dns_whitelist()
            self.assertIn("iptables not available; skipping DNS whitelist.", out.getvalue())

    def _install_real_uname_sh(self) -> None:
        shutil.copy2(FILES_DIR / "uname.sh", self.expressvpn_dir / "uname.sh")
        (self.expressvpn_dir / "uname.sh").chmod(0o755)
        _write_exec(
            self.bin_dir / "uname",
            """#!/usr/bin/env bash
if [[ "${1:-}" == "-r" ]]; then
  printf '%s\\n' "${FAKE_UNAME_R:-6.1.0}"
  exit 0
fi
exec /usr/bin/uname "$@"
""",
        )
        _write_exec(
            self.bin_dir / "expressvpnctl",
            """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_CTL_LOG:?}"
case "${1:-}" in
  --timeout) shift 2 ;;
esac
case "${1:-}" in
  get)
    if [[ "${2:-}" == "connectionstate" ]]; then
      cat "${FAKE_CTL_STATE_FILE:?}"
    fi
    exit 0
    ;;
  set)
    if [[ "${2:-}" == "networklock" && "${FAKE_CTL_NETWORKLOCK_FAIL:-0}" == "1" ]]; then
      echo "invalid networklock mode: ${3:-}" >&2
      exit 1
    fi
    exit 0
    ;;
  connect)
    if [[ "${FAKE_CTL_CONNECT_FAIL:-0}" == "1" ]]; then
      echo "connect failed" >&2
      exit 1
    fi
    printf 'Connected\\n' > "${FAKE_CTL_STATE_FILE:?}"
    exit 0
    ;;
  *) exit 0 ;;
esac
""",
        )

    def test_network_lock_hook_runs_uname_for_all_network_modes(self) -> None:
        self._install_real_uname_sh()
        cases = (
            ("on", "6.1.0", "set networklock true"),
            ("on", "4.4.180", "set networklock false"),
            ("off", "6.1.0", "set networklock false"),
            ("strict", "6.1.0", "set networklock strict"),
            ("", "6.1.0", "set networklock true"),
        )
        for network_mode, kernel, expected_ctl in cases:
            with self.subTest(network=network_mode, kernel=kernel):
                self.ctl_log.write_text("", encoding="utf-8")
                with self.runtime_env(NETWORK=network_mode, FAKE_UNAME_R=kernel) as runtime:
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        runtime.apply_network_rules_after_connect(strict_lock=True)
                    self.assertNotIn("skipping Network Lock", out.getvalue())
                ctl_lines = self.ctl_log.read_text(encoding="utf-8").splitlines()
                self.assertIn(expected_ctl, ctl_lines)

        # Strict mode still aborts when uname.sh fails (e.g. rejected pass-through mode).
        with self.runtime_env(NETWORK="invalid-mode", FAKE_CTL_NETWORKLOCK_FAIL="1") as runtime:
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    runtime.apply_network_rules_after_connect(strict_lock=True)
            self.assertEqual(ctx.exception.code, 1)

        # Non-strict mode (reconnect) logs and continues without raising.
        with self.runtime_env(NETWORK="invalid-mode", FAKE_CTL_NETWORKLOCK_FAIL="1") as runtime:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                runtime.apply_network_rules_after_connect(strict_lock=False)
            self.assertIn("Unable to apply Network Lock after connect.", out.getvalue())

    def test_reconnect_applies_network_off_and_passthrough_modes(self) -> None:
        self._install_real_uname_sh()
        for network_mode, expected_ctl in (
            ("off", "set networklock false"),
            ("strict", "set networklock strict"),
        ):
            with self.subTest(network=network_mode):
                self.ctl_log.write_text("", encoding="utf-8")
                self.ctl_state.write_text("Disconnected\n", encoding="utf-8")
                with self.runtime_env(
                    NETWORK=network_mode,
                    CONNECT_TIMEOUT="1.0",
                    CONNECT_POLL_INTERVAL="0.05",
                ) as runtime:
                    runtime.target = "japan-tokyo"
                    runtime.supervise_connection_once()
                ctl_lines = self.ctl_log.read_text(encoding="utf-8").splitlines()
                self.assertIn("connect japan-tokyo", ctl_lines)
                self.assertIn(expected_ctl, ctl_lines)

    def test_initial_handshake_disables_network_lock_and_aborts_on_timeout(self) -> None:
        self._install_real_uname_sh()
        self.ctl_log.write_text("", encoding="utf-8")
        self.ctl_state.write_text("Disconnected\n", encoding="utf-8")
        with self.runtime_env(
            NETWORK="strict",
            SERVER="japan-tokyo",
            CONNECT_TIMEOUT="0.1",
            CONNECT_POLL_INTERVAL="0.05",
        ) as runtime:
            runtime.wait_for_connection = lambda timeout=None, interval=None: False  # type: ignore[method-assign]
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    runtime.configure_preferences()
            self.assertEqual(ctx.exception.code, 1)
            self.assertTrue(runtime._failure_flag.exists())
        ctl_lines = self.ctl_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("set networklock false", ctl_lines)
        self.assertNotIn("set networklock strict", ctl_lines)

    def test_reconnect_reapplies_rules_clears_flag_and_does_not_duplicate(self) -> None:
        with self.runtime_env(
            LAN_CIDR="192.168.55.0/24",
            WHITELIST_DNS="1.1.1.1",
            CONNECT_TIMEOUT="1.0",
            CONNECT_POLL_INTERVAL="0.05",
        ) as runtime:
            runtime.target = "japan-tokyo"
            runtime._failure_flag.touch()
            runtime.supervise_connection_once()
            runtime.supervise_connection_once()

            self.assertFalse(runtime._failure_flag.exists())
            self.assertEqual(runtime.vpn_failure_count, 0)
            ctl_log = self.ctl_log.read_text(encoding="utf-8")
            self.assertGreaterEqual(ctl_log.count("connect japan-tokyo"), 1)
            ip_log = self.ip_log.read_text(encoding="utf-8")
            self.assertGreaterEqual(
                ip_log.count("route replace 192.168.55.0/24 via 172.17.0.1 dev eth0"), 1
            )
            rules = [
                line
                for line in self.rules_file.read_text(encoding="utf-8").splitlines()
                if line
            ]
            self.assertEqual(len(rules), 2)
            self.assertTrue(any("-p udp -m udp --dport 53" in line for line in rules))
            self.assertTrue(any("-p tcp -m tcp --dport 53" in line for line in rules))
            self.assertTrue(self.uname_log.exists())

    def test_ensure_dns_whitelist_position_reorders_without_duplicates(self) -> None:
        output_file = self.logs_dir / "iptables_output_rules"
        _write_exec(
            self.bin_dir / "iptables",
            f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${{FAKE_IPTABLES_LOG:?}}"
output_file="{output_file}"
case "${{1:-}}" in
  -S)
    if [[ "${{2:-}}" == "xvpn_dns_ip_exceptions" ]]; then
      [[ -f "${{FAKE_IPTABLES_CHAIN_FILE:?}}" ]] && exit 0
      exit 1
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
      if [[ "${{FAKE_IPTABLES_DELETE_FAIL:-0}}" == "1" ]]; then
        exit 1
      fi
      if [[ "${{FAKE_IPTABLES_DELETE_NOOP:-0}}" == "1" ]]; then
        exit 0
      fi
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
      target="${{5:-}}"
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

        # Moves xvpn_dns_ip_exceptions ahead of evpn.OUTPUT and removes duplicates.
        output_file.write_text(
            "-j evpn.OUTPUT\n-j xvpn_dns_ip_exceptions\n-j xvpn_dns_ip_exceptions\n",
            encoding="utf-8",
        )
        with self.runtime_env(WHITELIST_DNS="1.1.1.1,2606:4700:4700::1111") as runtime:
            self.assertTrue(supervisor.ensure_dns_whitelist_position())
            # apply_dns_whitelist also reasserts position 1 when already attached behind evpn.OUTPUT.
            output_file.write_text("-j evpn.OUTPUT\n-j xvpn_dns_ip_exceptions\n", encoding="utf-8")
            runtime.apply_dns_whitelist()

        rules = [line for line in output_file.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(rules, ["-j xvpn_dns_ip_exceptions", "-j evpn.OUTPUT"])
        self.assertFalse(self.ip6tables_log.exists())

        # Empty and IPv6-only WHITELIST_DNS skip without touching iptables.
        for dns_value in ("", " , ", "2606:4700:4700::1111"):
            with self.subTest(whitelist_dns=dns_value):
                self.iptables_log.write_text("", encoding="utf-8")
                output_file.write_text("-j evpn.OUTPUT\n-j xvpn_dns_ip_exceptions\n", encoding="utf-8")
                with self.runtime_env(WHITELIST_DNS=dns_value):
                    self.assertFalse(supervisor.ensure_dns_whitelist_position())
                self.assertEqual(self.iptables_log.read_text(encoding="utf-8").strip(), "")
                self.assertEqual(
                    output_file.read_text(encoding="utf-8").splitlines(),
                    ["-j evpn.OUTPUT", "-j xvpn_dns_ip_exceptions"],
                )

        # Missing chain returns False cleanly without inserting.
        self.chain_file.unlink()
        self.iptables_log.write_text("", encoding="utf-8")
        output_file.write_text("-j evpn.OUTPUT\n", encoding="utf-8")
        with self.runtime_env(WHITELIST_DNS="1.1.1.1"):
            self.assertFalse(supervisor.ensure_dns_whitelist_position())
        self.assertEqual(output_file.read_text(encoding="utf-8").splitlines(), ["-j evpn.OUTPUT"])
        self.assertNotIn("-I OUTPUT", self.iptables_log.read_text(encoding="utf-8"))
        self.chain_file.touch()

        # Failed -D does not insert a duplicate jump rule.
        output_file.write_text("-j evpn.OUTPUT\n-j xvpn_dns_ip_exceptions\n", encoding="utf-8")
        logs: list[str] = []
        with self.runtime_env(WHITELIST_DNS="1.1.1.1", FAKE_IPTABLES_DELETE_FAIL="1"):
            self.assertFalse(supervisor.ensure_dns_whitelist_position(log_fn=logs.append))
        self.assertEqual(
            output_file.read_text(encoding="utf-8").splitlines(),
            ["-j evpn.OUTPUT", "-j xvpn_dns_ip_exceptions"],
        )
        self.assertTrue(any("Failed to re-position DNS whitelist chain" in line for line in logs))

        # No-op -D stops after bounded attempts without duplicating or looping forever.
        output_file.write_text("-j evpn.OUTPUT\n-j xvpn_dns_ip_exceptions\n", encoding="utf-8")
        logs.clear()
        with self.runtime_env(WHITELIST_DNS="1.1.1.1", FAKE_IPTABLES_DELETE_NOOP="1"):
            self.assertFalse(supervisor.ensure_dns_whitelist_position(log_fn=logs.append))
        self.assertEqual(
            output_file.read_text(encoding="utf-8").splitlines(),
            ["-j evpn.OUTPUT", "-j xvpn_dns_ip_exceptions"],
        )
        self.assertTrue(any("duplicate OUTPUT jumps" in line for line in logs))

    def test_repeated_reconnect_failures_mark_flag_at_threshold(self) -> None:
        with self.runtime_env(
            FAKE_CTL_CONNECT_FAIL="1",
            RECONNECT_FAILURE_THRESHOLD="2",
            CONNECTION_CHECK_INTERVAL="1",
        ) as runtime:
            runtime.target = "japan-tokyo"
            self.assertFalse(runtime._failure_flag.exists())
            runtime.supervise_connection_once()
            self.assertEqual(runtime.vpn_failure_count, 1)
            self.assertFalse(runtime._failure_flag.exists())
            runtime.supervise_connection_once()
            self.assertEqual(runtime.vpn_failure_count, 2)
            self.assertTrue(runtime._failure_flag.exists())
            self.assertEqual(self.rules_file.read_text(encoding="utf-8").strip(), "")


if __name__ == "__main__":
    unittest.main()
