#!/usr/bin/env python3
"""Credential-free lifecycle tests for files/start.sh and files/supervisor.py.

Uses a temporary sandbox with fake expressvpnctl/service/ip/iptables/microsocks/
busybox/socat executables. Requires no account, credentials, TUN device, or
external network.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FILES_DIR = REPO_ROOT / "files"

sys.path.insert(0, str(FILES_DIR))
import supervisor  # noqa: E402


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until(predicate: Any, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def stage_sandbox(tmp_dir: Path) -> dict[str, Path]:
    expressvpn_dir = tmp_dir / "expressvpn"
    bin_dir = tmp_dir / "bin"
    init_dir = tmp_dir / "etc/init.d"
    net_dir = tmp_dir / "sys/class/net"
    state_dir = tmp_dir / "tmp/expressvpn"
    logs_dir = tmp_dir / "logs"

    for path in (expressvpn_dir, bin_dir, init_dir, net_dir, state_dir, logs_dir):
        path.mkdir(parents=True, exist_ok=True)

    replacements = [
        ("/tmp/expressvpn/reconnect-failure.flag", str(state_dir / "reconnect-failure.flag")),
        ("/tmp/expressvpn-metrics.state", str(tmp_dir / "tmp/expressvpn-metrics.state")),
        ("/tmp/expressvpn-metrics.lock", str(tmp_dir / "tmp/expressvpn-metrics.lock")),
        ("/tmp/metrics-httpd.log", str(tmp_dir / "tmp/metrics-httpd.log")),
        ("/tmp/metrics-socat.log", str(tmp_dir / "tmp/metrics-socat.log")),
        ("/etc/init.d/expressvpn", str(init_dir / "expressvpn")),
        ("/etc/resolv.conf", str(tmp_dir / "etc/resolv.conf")),
        ("/sys/class/net", str(net_dir)),
        ("/expressvpn", str(expressvpn_dir)),
    ]
    mapping = dict(replacements)
    pattern = re.compile("|".join(re.escape(k) for k, _ in replacements))

    for item in FILES_DIR.iterdir():
        if item.is_file():
            content = pattern.sub(lambda m: mapping[m.group(0)], item.read_text(encoding="utf-8"))
            target = expressvpn_dir / item.name
            target.write_text(content, encoding="utf-8")
            target.chmod(item.stat().st_mode)

    (tmp_dir / "etc/resolv.conf").write_text("nameserver 1.1.1.1\n", encoding="utf-8")
    init_script = init_dir / "expressvpn-service"
    init_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    init_script.chmod(0o755)

    # GNU-compatible stat wrapper on macOS for control-server.sh (-c %Y).
    _write_exec(
        bin_dir / "stat",
        """#!/usr/bin/env bash
if [[ "${1:-}" == "-c" && "${2:-}" == "%Y" && -n "${3:-}" ]]; then
  python3 -c 'import os, sys; print(int(os.stat(sys.argv[1]).st_mtime))' "$3"
  exit $?
fi
for candidate in /usr/bin/stat /bin/stat; do
  [[ -x "$candidate" ]] && exec "$candidate" "$@"
done
exit 1
""",
    )

    _write_exec(
        bin_dir / "umount",
        "#!/usr/bin/env bash\nexit 0\n",
    )

    _write_exec(
        bin_dir / "uname",
        """#!/usr/bin/env bash
if [[ "${1:-}" == "-r" ]]; then
  printf '%s\\n' "${FAKE_UNAME_R:-6.1.0}"
  exit 0
fi
exec /usr/bin/uname "$@"
""",
    )

    _write_exec(
        bin_dir / "service",
        """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_SERVICE_LOG:?}"
if [[ "${2:-}" == "start" && -n "${FAKE_DAEMON_FAIL_FILE:-}" && -f "${FAKE_DAEMON_FAIL_FILE}" ]]; then
  echo "daemon start failed" >&2
  exit 1
fi
if [[ "${2:-}" == "start" && -n "${FAKE_DAEMON_CLEAR_ON_START:-}" && -n "${FAKE_DAEMON_DOWN_FILE:-}" ]]; then
  rm -f "${FAKE_DAEMON_DOWN_FILE}"
fi
echo "expressvpn-service $*"
""",
    )

    _write_exec(
        bin_dir / "ip",
        """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_IP_LOG:?}"
if [[ "${1:-}" == "route" && "${2:-}" == "show" && "${3:-}" == "default" ]]; then
  printf 'default via 172.17.0.1 dev eth0\\n'
fi
exit 0
""",
    )

    _write_exec(
        bin_dir / "iptables",
        """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_IPTABLES_LOG:?}"
exit 0
""",
    )

    _write_exec(
        bin_dir / "expressvpnctl",
        """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_CTL_LOG:?}"
case "${1:-}" in --timeout) shift 2 ;; esac
case "${1:-}" in
  status)
    if [[ -n "${FAKE_DAEMON_DOWN_FILE:-}" && -f "${FAKE_DAEMON_DOWN_FILE}" ]]; then
      exit 1
    fi
    echo "Connected to smart"
    ;;
  login)
    exit 0
    ;;
  background)
    exit 0
    ;;
  connect)
    target="${2:-smart}"
    if [[ -n "${FAKE_CONNECT_FAIL_FILE:-}" && -f "${FAKE_CONNECT_FAIL_FILE}" ]]; then
      echo "connect failed" >&2
      exit 1
    fi
    if [[ -n "${FAKE_CTL_CONNECT_SET_CONNECTED:-}" && "${FAKE_CTL_CONNECT_SET_CONNECTED}" == "1" ]]; then
      printf 'Connected\\n' > "${FAKE_CTL_STATE_FILE:?}"
      mkdir -p "${FAKE_TUN_DIR:?}"
    fi
    printf 'Connected to %s\\n' "$target"
    ;;
  disconnect)
    if [[ "${FAKE_CTL_DISCONNECT_FAIL:-0}" == "1" ]]; then
      echo "Disconnect failed" >&2
      exit 1
    fi
    if [[ "${FAKE_DISCONNECT_SETS_STATE:-0}" == "1" && -n "${FAKE_CTL_STATE_FILE:-}" ]]; then
      printf 'Disconnected\\n' > "${FAKE_CTL_STATE_FILE}"
    fi
    echo "Disconnected"
    ;;
  set)
    exit 0
    ;;
  get)
    case "${2:-}" in
      connectionstate)
        if [[ -n "${FAKE_CTL_STATE_FILE:-}" && -f "${FAKE_CTL_STATE_FILE}" ]]; then
          cat "${FAKE_CTL_STATE_FILE}"
        else
          printf '%s\\n' "${FAKE_CTL_CONNECTIONSTATE:-Connected}"
        fi
        ;;
      smart) printf '' ;;
      region) printf 'germany-frankfurt-1\\n' ;;
      protocol) printf 'lightwayudp\\n' ;;
      allowlan) printf 'true\\n' ;;
      vpnip) printf '10.8.0.2\\n' ;;
      regions) printf 'smart\\ngermany-frankfurt-1\\nusa-new-york-1\\njapan-tokyo-1\\n' ;;
    esac
    ;;
esac
""",
    )

    _write_exec(
        bin_dir / "microsocks",
        """#!/usr/bin/env bash
count_file="${FAKE_SOCKS_COUNT_FILE:-}"
if [[ -n "$count_file" ]]; then
  count=0
  [[ -f "$count_file" ]] && count=$(cat "$count_file")
  count=$((count + 1))
  printf '%s' "$count" > "$count_file"
fi
pid_file="${FAKE_SOCKS_PID_FILE:-}"
[[ -n "$pid_file" ]] && printf '%s\\n' "$$" > "$pid_file"
socks_ip="0.0.0.0"
socks_port="1080"
while [[ $# -gt 0 ]]; do
  case "$1" in
    -i) socks_ip="${2:-0.0.0.0}"; shift ;;
    -p) socks_port="${2:-1080}"; shift ;;
    -u|-P|-w) shift ;;
  esac
  shift
done
if [[ -n "${FAKE_SOCKS_FAIL_UNTIL:-}" && -n "$count_file" && "$count" -le "${FAKE_SOCKS_FAIL_UNTIL}" ]]; then
  echo "simulated microsocks crash #$count" >&2
  exit 17
fi
if [[ "${FAKE_SOCKS_NO_LISTEN:-0}" == "1" ]]; then
  trap 'exit 0' TERM INT
  while true; do sleep 0.1; done
fi
exec python3 - "$socks_ip" "$socks_port" "${FAKE_SOCKS_BIND_FAIL:-0}" <<'PY'
import errno, signal, socket, sys, time
host = sys.argv[1]
port = int(sys.argv[2])
if host in ("", "0.0.0.0", "*"):
    host = "127.0.0.1"
elif host in ("::", "::0"):
    host = "::1"
family = socket.AF_INET6 if ":" in host else socket.AF_INET
srv = socket.socket(family, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
if sys.argv[3] == "1":
    # Occupy the requested port briefly, then exit non-zero like a bind failure.
    blocker = socket.socket(family, socket.SOCK_STREAM)
    blocker.bind((host, port))
    blocker.listen(1)
    print(f"bind: address already in use {host}:{port}", file=sys.stderr)
    sys.exit(errno.EADDRINUSE)
srv.bind((host, port))
srv.listen(16)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
while True:
    try:
        conn, _ = srv.accept()
        conn.close()
    except Exception:
        time.sleep(0.05)
PY
""",
    )

    _write_exec(
        bin_dir / "busybox",
        """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_BUSYBOX_LOG:?}"
if [[ "${FAKE_BUSYBOX_FAIL:-0}" == "1" ]]; then
  echo "bind: Permission denied" >&2
  exit 1
fi
[[ -n "${FAKE_METRICS_PID_FILE:-}" ]] && printf '%s\\n' "$$" > "${FAKE_METRICS_PID_FILE}"
trap 'exit 0' TERM INT
while true; do sleep 0.1; done
""",
    )

    _write_exec(
        bin_dir / "socat",
        """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_SOCAT_LOG:?}"
if [[ "${FAKE_SOCAT_FAIL:-0}" == "1" ]]; then
  echo "socat failed" >&2
  exit 1
fi
[[ -n "${FAKE_METRICS_PID_FILE:-}" ]] && printf '%s\\n' "$$" > "${FAKE_METRICS_PID_FILE}"
trap 'exit 0' TERM INT
while true; do sleep 0.1; done
""",
    )

    return {
        "tmp": tmp_dir,
        "expressvpn": expressvpn_dir,
        "bin": bin_dir,
        "state_dir": state_dir,
        "tun_dir": net_dir / "tun0",
        "logs": logs_dir,
        "failure_flag": state_dir / "reconnect-failure.flag",
        "desired_state": state_dir / "desired-state.json",
        "health_file": state_dir / "service-health.json",
        "pid_file": state_dir / "supervisor.pid",
        "ctl_log": logs_dir / "ctl.log",
        "service_log": logs_dir / "service.log",
        "ip_log": logs_dir / "ip.log",
        "iptables_log": logs_dir / "iptables.log",
        "busybox_log": logs_dir / "busybox.log",
        "socat_log": logs_dir / "socat.log",
    }


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def base_env(sb: dict[str, Path], **extra: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{sb['bin']}:{env.get('PATH', '/usr/bin:/bin')}",
            "CODE": "dummy-activation-secret-xyz",
            "SERVER": "smart",
            "PROTOCOL": "lightwayudp",
            "NETWORK": "on",
            "ALLOW_LAN": "true",
            "SOCKS": "off",
            "CONTROL_SERVER": "off",
            "METRICS_PROMETHEUS": "off",
            "CONNECTION_CHECK_INTERVAL": "0.2",
            "CONNECT_TIMEOUT": "0.5",
            "CONNECT_POLL_INTERVAL": "0.05",
            "RECONNECT_FAILURE_THRESHOLD": "2",
            "SERVICE_RESTART_BACKOFF_BASE": "0.1",
            "SERVICE_RESTART_MAX_BACKOFF": "0.3",
            "SERVICE_FAILURE_THRESHOLD": "2",
            "SHUTDOWN_TIMEOUT": "2.0",
            "FAKE_CTL_LOG": str(sb["ctl_log"]),
            "FAKE_SERVICE_LOG": str(sb["service_log"]),
            "FAKE_IP_LOG": str(sb["ip_log"]),
            "FAKE_IPTABLES_LOG": str(sb["iptables_log"]),
            "FAKE_BUSYBOX_LOG": str(sb["busybox_log"]),
            "FAKE_SOCAT_LOG": str(sb["socat_log"]),
            "FAKE_TUN_DIR": str(sb["tun_dir"]),
        }
    )
    env.update(extra)
    return env


class SupervisorLifecycleTests(unittest.TestCase):
    def test_region_normalization_and_candidates(self) -> None:
        self.assertEqual(supervisor.normalize_region("  USA_New  York "), "usa-new-york")
        self.assertEqual(supervisor.normalize_region("   "), "smart")
        self.assertEqual(supervisor.region_candidates("smart"), ["smart"])
        self.assertEqual(supervisor.region_candidates("USA New York"), ["usa-new-york", "usa-new-york-1"])
        self.assertEqual(supervisor.region_candidates("germany-frankfurt-1"), ["germany-frankfurt-1"])

    def test_metrics_bind_ip_validation_and_listen_specs(self) -> None:
        self.assertEqual(str(supervisor._parse_bind_ip("METRICS_IP", None)), "0.0.0.0")
        self.assertEqual(str(supervisor._parse_bind_ip("METRICS_IP", "")), "0.0.0.0")
        self.assertEqual(str(supervisor._parse_bind_ip("METRICS_IP", "   ")), "0.0.0.0")
        self.assertEqual(
            supervisor._metrics_listen_specs(supervisor._parse_bind_ip("METRICS_IP", None), "9797"),
            ("0.0.0.0:9797", "TCP-LISTEN:9797,reuseaddr,fork"),
        )
        self.assertEqual(
            supervisor._metrics_listen_specs(supervisor._parse_bind_ip("METRICS_IP", "127.0.0.1"), "9797"),
            ("127.0.0.1:9797", "TCP-LISTEN:9797,reuseaddr,fork,bind=127.0.0.1"),
        )
        self.assertEqual(
            supervisor._metrics_listen_specs(supervisor._parse_bind_ip("METRICS_IP", "::"), "9797"),
            ("[::]:9797", "TCP6-LISTEN:9797,reuseaddr,fork"),
        )
        self.assertEqual(
            supervisor._metrics_listen_specs(supervisor._parse_bind_ip("METRICS_IP", "0:0:0:0:0:0:0:1"), "9797"),
            ("[::1]:9797", "TCP6-LISTEN:9797,reuseaddr,fork,bind=[::1]"),
        )
        for bad in ("not-an-ip", "999.0.0.1", "127.0.0.1,reuseaddr", "[::1]", "fe80::1%eth0"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "METRICS_IP"):
                    supervisor._parse_bind_ip("METRICS_IP", bad)

    def test_metrics_bind_ip_threaded_to_httpd_and_socat_fallback(self) -> None:
        cases = [
            (
                "default_ipv4",
                {},
                "0.0.0.0:19791",
                "TCP-LISTEN:19791,reuseaddr,fork",
                False,
            ),
            (
                "custom_ipv4",
                {"METRICS_IP": "127.0.0.1"},
                "127.0.0.1:19791",
                "TCP-LISTEN:19791,reuseaddr,fork,bind=127.0.0.1",
                True,
            ),
            (
                "custom_ipv6",
                {"METRICS_IP": "::1"},
                "[::1]:19791",
                "TCP6-LISTEN:19791,reuseaddr,fork,bind=[::1]",
                True,
            ),
        ]
        for label, extra_ip, expected_httpd, expected_socat, expect_bind in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
                    sb = stage_sandbox(Path(td))
                    sb["tun_dir"].mkdir(parents=True, exist_ok=True)
                    env = base_env(
                        sb,
                        METRICS_PROMETHEUS="on",
                        METRICS_PORT="19791",
                        FAKE_BUSYBOX_FAIL="1",
                        **extra_ip,
                    )
                    res = subprocess.run(
                        ["bash", str(sb["expressvpn"] / "start.sh"), "true"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                    httpd_line = sb["busybox_log"].read_text(encoding="utf-8").splitlines()[0]
                    socat_line = sb["socat_log"].read_text(encoding="utf-8").splitlines()[0]
                    self.assertIn(f"-p {expected_httpd} ", httpd_line)
                    self.assertIn(f" {expected_socat} EXEC:", socat_line)
                    if not expect_bind:
                        self.assertNotIn(",bind=", socat_line)

    def test_metrics_bind_ip_invalid_stops_startup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            env = base_env(
                sb,
                METRICS_PROMETHEUS="on",
                METRICS_PORT="19792",
                METRICS_IP="127.0.0.1,exec:id",
            )
            res = subprocess.run(
                ["bash", str(sb["expressvpn"] / "start.sh"), "true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
            self.assertIn("METRICS_IP must be a valid IPv4 or IPv6 address", res.stdout)
            self.assertFalse(sb["busybox_log"].exists())
            self.assertFalse(sb["socat_log"].exists())

    def test_entrypoint_missing_ctl_and_empty_code(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            res_no_ctl = subprocess.run(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env={"PATH": "/usr/bin:/bin", "HOME": td},
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res_no_ctl.returncode, 1)
            self.assertIn("expressvpnctl not found", res_no_ctl.stdout)

            res_no_code = subprocess.run(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=base_env(sb, CODE=""),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res_no_code.returncode, 1)
            self.assertIn("Activation code is required", res_no_code.stdout)
            self.assertFalse(sb["pid_file"].exists())

    def test_initial_connection_timeout_suppresses_network_lock_and_cleans_child(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            metrics_pid_file = sb["tmp"] / "metrics.pid"
            env = base_env(
                sb,
                NETWORK="on",
                METRICS_PROMETHEUS="on",
                METRICS_PORT="19797",
                CONNECT_TIMEOUT="0.25",
                CONNECT_POLL_INTERVAL="0.05",
                FAKE_CTL_CONNECTIONSTATE="Connecting",
                FAKE_METRICS_PID_FILE=str(metrics_pid_file),
            )
            res = subprocess.run(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
            self.assertIn("Timed out waiting for VPN connection", res.stdout)
            self.assertIn("suppressing Network Lock", res.stdout)
            self.assertNotIn("dummy-activation-secret-xyz", res.stdout + res.stderr)

            ctl_lines = sb["ctl_log"].read_text(encoding="utf-8").splitlines()
            self.assertIn("set networklock false", ctl_lines)
            self.assertNotIn("set networklock true", ctl_lines)
            self.assertNotIn("set autoconnect true", ctl_lines)

            self.assertTrue(sb["failure_flag"].exists())
            health = json.loads(sb["health_file"].read_text(encoding="utf-8"))
            self.assertFalse(health["healthy"])
            self.assertFalse(health["vpn"]["connected"])
            if metrics_pid_file.exists():
                metrics_pid = int(metrics_pid_file.read_text().strip())
                self.assertTrue(wait_until(lambda: not pid_alive(metrics_pid), timeout=3.0))

    def test_socks_crash_detected_restarted_with_backoff_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            socks_count = sb["tmp"] / "socks.count"
            env = base_env(
                sb,
                SOCKS="on",
                SOCKS_USER="alice",
                SOCKS_PASS="super-secret-socks-pw",
                FAKE_SOCKS_COUNT_FILE=str(socks_count),
                FAKE_SOCKS_FAIL_UNTIL="2",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                recovered = wait_until(
                    lambda: sb["health_file"].exists()
                    and json.loads(sb["health_file"].read_text())["services"]["socks"]["restarts"] >= 2
                    and json.loads(sb["health_file"].read_text())["services"]["socks"]["running"] is True,
                    timeout=6.0,
                )
                self.assertTrue(recovered, "expected microsocks to restart twice and stabilize")
                health = json.loads(sb["health_file"].read_text())
                self.assertEqual(health["services"]["socks"]["restarts"], 2)
                self.assertTrue(health["services"]["socks"]["running"])
                self.assertEqual(health["services"]["socks"]["last_exit_code"], 17)
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("Service socks exited unexpectedly (code 17", out)
            self.assertIn("Restarted service socks", out)
            self.assertNotIn("super-secret-socks-pw", out + err)

    def test_socks_valid_config_starts_and_confirms_listening(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            env = base_env(
                sb,
                SOCKS="on",
                SOCKS_IP="127.0.0.1",
                SOCKS_PORT="19871",
                SOCKS_USER="alice",
                SOCKS_PASS="super-secret-socks-pw",
                SOCKS_START_TIMEOUT="2.0",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(
                    wait_until(
                        lambda: sb["health_file"].exists()
                        and json.loads(sb["health_file"].read_text())["services"]["socks"]["running"],
                        timeout=5.0,
                    )
                )
                with socket.create_connection(("127.0.0.1", 19871), timeout=1.0):
                    pass
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("SOCKS proxy is listening on 127.0.0.1:19871", out)
            self.assertIn("Starting microsocks on 127.0.0.1:19871", out)

    def test_socks_invalid_auth_combinations_fail_before_launch(self) -> None:
        cases = [
            ("auth_once", {"SOCKS_AUTH_ONCE": "true"}, "SOCKS_AUTH_ONCE requires both SOCKS_USER and SOCKS_PASS"),
            (
                "whitelist",
                {"SOCKS_WHITELIST": "127.0.0.1"},
                "SOCKS_WHITELIST requires both SOCKS_USER and SOCKS_PASS",
            ),
        ]
        for label, extra, expected in cases:
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
                    sb = stage_sandbox(Path(td))
                    sb["tun_dir"].mkdir(parents=True, exist_ok=True)
                    count_file = sb["tmp"] / "socks.count"
                    env = base_env(
                        sb,
                        SOCKS="on",
                        SOCKS_USER="",
                        SOCKS_PASS="",
                        SOCKS_PORT="19872",
                        FAKE_SOCKS_COUNT_FILE=str(count_file),
                        **extra,
                    )
                    result = subprocess.run(
                        ["bash", str(sb["expressvpn"] / "start.sh"), "true"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(expected, result.stdout)
                    self.assertFalse(count_file.exists(), "microsocks must not be launched")

    def test_socks_non_listening_process_is_terminated_and_marked_unhealthy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            env = base_env(
                sb,
                SOCKS="on",
                SOCKS_IP="127.0.0.1",
                SOCKS_PORT="19873",
                SOCKS_START_TIMEOUT="0.2",
                SOCKS_HEALTH_CHECK_INTERVAL="0.15",
                SERVICE_FAILURE_THRESHOLD="2",
                FAKE_SOCKS_NO_LISTEN="1",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(
                    wait_until(
                        lambda: sb["health_file"].exists()
                        and json.loads(sb["health_file"].read_text())["services"]["socks"]["healthy"] is False,
                        timeout=6.0,
                    )
                )
                health = json.loads(sb["health_file"].read_text())
                self.assertFalse(health["healthy"])
                self.assertFalse(health["services"]["socks"]["healthy"])
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("SOCKS proxy failed to listen on 127.0.0.1:19873", out)

    def test_tcp_probe_address_mapping(self) -> None:
        self.assertEqual(supervisor._tcp_probe_address(""), "127.0.0.1")
        self.assertEqual(supervisor._tcp_probe_address("0.0.0.0"), "127.0.0.1")
        self.assertEqual(supervisor._tcp_probe_address("*"), "127.0.0.1")
        self.assertEqual(supervisor._tcp_probe_address("::"), "::1")
        self.assertEqual(supervisor._tcp_probe_address("::0"), "::1")
        self.assertEqual(supervisor._tcp_probe_address("127.0.0.1"), "127.0.0.1")
        self.assertEqual(supervisor._tcp_probe_address("::1"), "::1")
        self.assertEqual(supervisor._tcp_probe_address("10.0.0.5"), "10.0.0.5")

    def test_control_server_repeated_failure_marks_unhealthy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            # Replace control-server.sh with a stub that always fails immediately.
            ctrl = sb["expressvpn"] / "control-server.sh"
            ctrl.write_text("#!/usr/bin/env bash\necho ctrl-boom >&2\nexit 23\n", encoding="utf-8")
            ctrl.chmod(0o755)
            env = base_env(sb, CONTROL_SERVER="on", SERVICE_FAILURE_THRESHOLD="2")
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                flagged = wait_until(
                    lambda: sb["health_file"].exists()
                    and json.loads(sb["health_file"].read_text())["services"]["control_server"]["consecutive_failures"] >= 2
                    and json.loads(sb["health_file"].read_text())["services"]["control_server"]["healthy"] is False,
                    timeout=6.0,
                )
                self.assertTrue(flagged, "expected control_server to be marked unhealthy")
                health = json.loads(sb["health_file"].read_text())
                self.assertFalse(health["healthy"])
                self.assertFalse(health["services"]["control_server"]["healthy"])
                self.assertEqual(health["services"]["control_server"]["last_exit_code"], 23)
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("Service control_server exited unexpectedly (code 23", out)
            self.assertIn("Service control_server exceeded failure threshold", out)

    def test_control_server_non_listening_process_is_restarted_and_marked_unhealthy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            port = free_local_port()
            ctrl = sb["expressvpn"] / "control-server.sh"
            ctrl.write_text(
                "#!/usr/bin/env bash\ntrap 'exit 0' TERM INT\nwhile true; do sleep 0.1; done\n",
                encoding="utf-8",
            )
            ctrl.chmod(0o755)
            env = base_env(
                sb,
                CONTROL_SERVER="on",
                CONTROL_IP="127.0.0.1",
                CONTROL_PORT=str(port),
                CONTROL_HEALTH_CHECK_INTERVAL="0.15",
                SERVICE_FAILURE_THRESHOLD="2",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                flagged = wait_until(
                    lambda: sb["health_file"].exists()
                    and json.loads(sb["health_file"].read_text())["services"]["control_server"]["restarts"] >= 1
                    and json.loads(sb["health_file"].read_text())["services"]["control_server"]["consecutive_failures"] >= 2
                    and json.loads(sb["health_file"].read_text())["services"]["control_server"]["healthy"] is False,
                    timeout=6.0,
                )
                self.assertTrue(flagged, "expected non-listening control_server to restart and be marked unhealthy")
                health = json.loads(sb["health_file"].read_text())
                self.assertFalse(health["healthy"])
                self.assertFalse(health["services"]["control_server"]["healthy"])
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("Service control_server health probe failed", out)
            self.assertIn("Service control_server exceeded failure threshold", out)

    def test_control_server_healthy_listener_remains_healthy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            port = free_local_port()
            ctrl = sb["expressvpn"] / "control-server.sh"
            ctrl.write_text(
                f"""#!/usr/bin/env bash
exec python3 - {port} <<'PY'
import signal, socket, sys, time
port = int(sys.argv[1])
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(16)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
while True:
    try:
        conn, _ = srv.accept()
        conn.close()
    except Exception:
        time.sleep(0.05)
PY
""",
                encoding="utf-8",
            )
            ctrl.chmod(0o755)
            env = base_env(
                sb,
                CONTROL_SERVER="on",
                CONTROL_IP="0.0.0.0",
                CONTROL_PORT=str(port),
                CONTROL_HEALTH_CHECK_INTERVAL="0.15",
                SERVICE_FAILURE_THRESHOLD="2",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                ready = wait_until(
                    lambda: sb["health_file"].exists()
                    and json.loads(sb["health_file"].read_text())["services"]["control_server"]["running"] is True,
                    timeout=5.0,
                )
                self.assertTrue(ready, "expected control_server to start listening")
                # Allow several health probe intervals to pass.
                time.sleep(0.6)
                health = json.loads(sb["health_file"].read_text())
                self.assertTrue(health["healthy"])
                self.assertTrue(health["services"]["control_server"]["healthy"])
                self.assertTrue(health["services"]["control_server"]["running"])
                self.assertEqual(health["services"]["control_server"]["restarts"], 0)
                self.assertEqual(health["services"]["control_server"]["consecutive_failures"], 0)
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertNotIn("Service control_server health probe failed", out)

    def test_control_server_rapid_socat_failures_exit_and_transient_retries(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            port = free_local_port()
            # Persistent bind failure: wrapper exits with socat error after 3 rapid attempts.
            env = base_env(
                sb,
                CONTROL_IP="127.0.0.1",
                CONTROL_PORT=str(port),
                FAKE_SOCAT_FAIL="1",
            )
            res = subprocess.run(
                ["bash", str(sb["expressvpn"] / "control-server.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
            self.assertEqual(len(sb["socat_log"].read_text(encoding="utf-8").splitlines()), 3)
            self.assertIn("exiting for supervisor backoff", res.stdout + res.stderr)

            # Transient single failure: wrapper retries and stays up.
            sb["socat_log"].write_text("", encoding="utf-8")
            count_file = sb["tmp"] / "socat.count"
            _write_exec(
                sb["bin"] / "socat",
                """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "${FAKE_SOCAT_LOG:?}"
count=0
[[ -f "${FAKE_SOCAT_COUNT_FILE:?}" ]] && count=$(cat "${FAKE_SOCAT_COUNT_FILE}")
count=$((count + 1))
printf '%s' "$count" > "${FAKE_SOCAT_COUNT_FILE}"
if (( count == 1 )); then
  echo "transient bind error" >&2
  exit 1
fi
trap 'exit 0' TERM INT
while true; do sleep 0.1; done
""",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "control-server.sh")],
                env=base_env(
                    sb,
                    CONTROL_IP="127.0.0.1",
                    CONTROL_PORT=str(port),
                    FAKE_SOCAT_COUNT_FILE=str(count_file),
                ),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                retried = wait_until(
                    lambda: count_file.exists() and int(count_file.read_text().strip()) >= 2,
                    timeout=5.0,
                )
                self.assertTrue(retried, "expected control-server.sh to retry after transient socat failure")
                self.assertIsNone(proc.poll())
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                proc.communicate(timeout=5)

    def test_metrics_fallback_and_failure_marks_unhealthy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            env = base_env(
                sb,
                METRICS_PROMETHEUS="on",
                METRICS_PORT="19798",
                FAKE_BUSYBOX_FAIL="1",
                FAKE_SOCAT_FAIL="1",
                SERVICE_FAILURE_THRESHOLD="2",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                flagged = wait_until(
                    lambda: sb["health_file"].exists()
                    and json.loads(sb["health_file"].read_text())["services"]["metrics"]["healthy"] is False,
                    timeout=6.0,
                )
                self.assertTrue(flagged, "expected failed metrics exporter + fallback to be unhealthy")
                health = json.loads(sb["health_file"].read_text())
                self.assertFalse(health["healthy"])
                self.assertTrue(sb["socat_log"].exists() and sb["socat_log"].read_text().strip())
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("Metrics exporter failed to start", out)
            self.assertIn("Starting metrics fallback server", out)

    def test_daemon_failure_is_logged_and_restarted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            daemon_down = sb["tmp"] / "daemon.down"
            env = base_env(
                sb,
                FAKE_DAEMON_DOWN_FILE=str(daemon_down),
                FAKE_DAEMON_CLEAR_ON_START="1",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(wait_until(lambda: sb["health_file"].exists(), timeout=5.0))
                daemon_down.touch()
                self.assertTrue(
                    wait_until(
                        lambda: sb["health_file"].exists()
                        and json.loads(sb["health_file"].read_text())["services"]["vpn_daemon"]["restarts"] >= 1
                        and json.loads(sb["health_file"].read_text())["services"]["vpn_daemon"]["running"] is True,
                        timeout=6.0,
                    )
                )
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("VPN daemon check failed; attempting recovery.", out)
            self.assertIn("Restarted VPN daemon service", out)

    def test_control_api_desired_state_disconnect_settings_and_reconnect_target(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            state_file = sb["tmp"] / "ctl_state"
            state_file.write_text("Connected\n", encoding="utf-8")
            auth_toml = sb["tmp"] / "config.toml"
            auth_toml.write_text(
                '[[roles]]\nname = "admin"\nroutes = ["*"]\nauth = "basic"\n'
                'username = "admin"\npassword = "pw"\n',
                encoding="utf-8",
            )
            env = base_env(
                sb,
                SERVER="smart",
                AUTH_CONFIG=str(auth_toml),
                DESIRED_STATE_FILE=str(sb["desired_state"]),
                FAKE_CTL_STATE_FILE=str(state_file),
                FAKE_CTL_CONNECT_SET_CONNECTED="1",
                FAKE_DISCONNECT_SETS_STATE="1",
                CONNECTION_CHECK_INTERVAL="0.2",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(wait_until(lambda: sb["desired_state"].exists(), timeout=5.0))
                initial_ds = json.loads(sb["desired_state"].read_text())
                self.assertTrue(initial_ds["desired_connected"])
                self.assertEqual(initial_ds["target"], "smart")

                # Invoke staged control-server.sh --handle for POST /v1/disconnect.
                req_disc = (
                    "POST /v1/disconnect HTTP/1.1\r\n"
                    "Host: localhost\r\n"
                    "Authorization: Basic YWRtaW46cHc=\r\n"
                    "Content-Length: 0\r\n\r\n"
                )
                disc_res = subprocess.run(
                    ["bash", str(sb["expressvpn"] / "control-server.sh"), "--handle"],
                    input=req_disc,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertIn("200 OK", disc_res.stdout)
                self.assertFalse(json.loads(sb["desired_state"].read_text())["desired_connected"])

                # Simulate tun0 gone while disconnected; supervisor must NOT reconnect.
                sb["tun_dir"].rmdir()
                sb["ctl_log"].write_text("", encoding="utf-8")
                time.sleep(0.7)
                ctl_after_disc = sb["ctl_log"].read_text(encoding="utf-8")
                self.assertNotIn("connect ", ctl_after_disc)
                self.assertFalse(sb["failure_flag"].exists())

                # Update region & protocol via POST /v1/vpn/settings while still disconnected.
                settings_body = '{"region":"usa new york","protocol":"wireguard"}'
                req_settings = (
                    "POST /v1/vpn/settings HTTP/1.1\r\n"
                    "Host: localhost\r\n"
                    "Authorization: Basic YWRtaW46cHc=\r\n"
                    f"Content-Length: {len(settings_body)}\r\n\r\n"
                    f"{settings_body}"
                )
                set_res = subprocess.run(
                    ["bash", str(sb["expressvpn"] / "control-server.sh"), "--handle"],
                    input=req_settings,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertIn("200 OK", set_res.stdout)
                ds_after_set = json.loads(sb["desired_state"].read_text())
                self.assertFalse(ds_after_set["desired_connected"])
                self.assertEqual(ds_after_set["target"], "usa-new-york")
                self.assertEqual(ds_after_set["protocol"], "wireguard")

                # Connect to a new target via POST /v1/connect.
                conn_body = '{"server":"japan tokyo"}'
                req_conn = (
                    "POST /v1/connect HTTP/1.1\r\n"
                    "Host: localhost\r\n"
                    "Authorization: Basic YWRtaW46cHc=\r\n"
                    f"Content-Length: {len(conn_body)}\r\n\r\n"
                    f"{conn_body}"
                )
                conn_res = subprocess.run(
                    ["bash", str(sb["expressvpn"] / "control-server.sh"), "--handle"],
                    input=req_conn,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertIn("200 OK", conn_res.stdout)
                ds_after_conn = json.loads(sb["desired_state"].read_text())
                self.assertTrue(ds_after_conn["desired_connected"])
                self.assertEqual(ds_after_conn["target"], "japan-tokyo")

                # Simulate VPN loss; supervisor must reconnect to japan-tokyo, not smart.
                sb["ctl_log"].write_text("", encoding="utf-8")
                state_file.write_text("Disconnected\n", encoding="utf-8")
                self.assertTrue(
                    wait_until(
                        lambda: "connect japan-tokyo" in sb["ctl_log"].read_text(encoding="utf-8"),
                        timeout=4.0,
                    )
                )
                self.assertNotIn("connect smart", sb["ctl_log"].read_text(encoding="utf-8"))

                # Corrupt desired state must not crash supervisor.
                sb["desired_state"].write_text("{bad-json", encoding="utf-8")
                time.sleep(0.4)
                self.assertIsNone(proc.poll())
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("Desired VPN state updated via control API: disconnected.", out)
            self.assertIn("Desired VPN target updated via control API: japan-tokyo.", out)
            self.assertIn("Desired VPN protocol updated via control API: wireguard.", out)

    def test_failure_flag_set_at_threshold_and_cleared_only_on_connected_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            state_file = sb["tmp"] / "ctl_state"
            state_file.write_text("Connected\n", encoding="utf-8")
            fail_file = sb["tmp"] / "connect.fail"
            env = base_env(
                sb,
                FAKE_CTL_STATE_FILE=str(state_file),
                FAKE_CONNECT_FAIL_FILE=str(fail_file),
                RECONNECT_FAILURE_THRESHOLD="2",
                CONNECTION_CHECK_INTERVAL="0.15",
                CONNECT_TIMEOUT="0.2",
                CONNECT_POLL_INTERVAL="0.05",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(wait_until(lambda: sb["health_file"].exists(), timeout=5.0))
                fail_file.touch()
                state_file.write_text("Disconnected\n", encoding="utf-8")
                self.assertTrue(
                    wait_until(
                        lambda: sb["failure_flag"].exists()
                        and sb["health_file"].exists()
                        and json.loads(sb["health_file"].read_text(encoding="utf-8"))["healthy"] is False,
                        timeout=4.0,
                    )
                )

                # connect succeeds, but connectionstate remains Disconnected -> flag must stay set.
                fail_file.unlink()
                time.sleep(0.5)
                self.assertTrue(sb["failure_flag"].exists())

                # Once Connected and tun0 exists, flag clears.
                state_file.write_text("Connected\n", encoding="utf-8")
                sb["tun_dir"].mkdir(parents=True, exist_ok=True)
                self.assertTrue(
                    wait_until(
                        lambda: not sb["failure_flag"].exists()
                        and sb["health_file"].exists()
                        and json.loads(sb["health_file"].read_text(encoding="utf-8"))["healthy"] is True,
                        timeout=4.0,
                    )
                )
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)

            self.assertEqual(proc.returncode, 0, msg=out + err)

    def test_sigterm_and_sigint_stop_children_and_cleanup_state(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig.name):
                with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
                    sb = stage_sandbox(Path(td))
                    sb["tun_dir"].mkdir(parents=True, exist_ok=True)
                    socks_pid_file = sb["tmp"] / "socks.pid"
                    metrics_pid_file = sb["tmp"] / "metrics.pid"
                    ctrl_pid_file = sb["tmp"] / "ctrl.pid"
                    ctrl = sb["expressvpn"] / "control-server.sh"
                    ctrl.write_text(
                        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$$\" > '{ctrl_pid_file}'\n"
                        "trap 'exit 0' TERM INT\nwhile true; do sleep 0.1; done\n",
                        encoding="utf-8",
                    )
                    ctrl.chmod(0o755)
                    env = base_env(
                        sb,
                        SOCKS="on",
                        METRICS_PROMETHEUS="on",
                        METRICS_PORT="19799",
                        CONTROL_SERVER="on",
                        FAKE_SOCKS_PID_FILE=str(socks_pid_file),
                        FAKE_METRICS_PID_FILE=str(metrics_pid_file),
                    )
                    proc = subprocess.Popen(
                        ["bash", str(sb["expressvpn"] / "start.sh")],
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    self.assertTrue(
                        wait_until(
                            lambda: socks_pid_file.exists()
                            and metrics_pid_file.exists()
                            and ctrl_pid_file.exists()
                            and sb["pid_file"].exists()
                            and sb["health_file"].exists()
                            and sb["desired_state"].exists(),
                            timeout=6.0,
                        )
                    )
                    sb["failure_flag"].touch()
                    child_pids = [
                        int(socks_pid_file.read_text().strip()),
                        int(metrics_pid_file.read_text().strip()),
                        int(ctrl_pid_file.read_text().strip()),
                    ]
                    t0 = time.monotonic()
                    proc.send_signal(sig)
                    out, err = proc.communicate(timeout=5)
                    elapsed = time.monotonic() - t0

                    self.assertEqual(proc.returncode, 0, msg=out + err)
                    self.assertLess(elapsed, 3.0)
                    self.assertIn(f"Received {sig.name}; shutting down supervisor and child services.", out)
                    for cpid in child_pids:
                        self.assertTrue(wait_until(lambda p=cpid: not pid_alive(p), timeout=2.0))
                    self.assertFalse(sb["pid_file"].exists())
                    self.assertFalse(sb["health_file"].exists())
                    self.assertFalse(sb["desired_state"].exists())
                    self.assertFalse(sb["failure_flag"].exists())

    def test_sigterm_during_initial_connect_exits_cleanly_without_network_lock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            env = base_env(
                sb,
                NETWORK="on",
                CONNECT_TIMEOUT="10.0",
                CONNECT_POLL_INTERVAL="0.1",
                FAKE_CTL_CONNECTIONSTATE="Connecting",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertTrue(
                wait_until(lambda: sb["ctl_log"].exists() and "connect smart" in sb["ctl_log"].read_text(), timeout=5.0)
            )
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertNotIn("set networklock true", sb["ctl_log"].read_text(encoding="utf-8"))
            self.assertFalse(sb["failure_flag"].exists())
            self.assertFalse(sb["pid_file"].exists())

    def test_desired_disconnected_enforces_disconnect_and_handles_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            state_file = sb["tmp"] / "ctl_state"
            state_file.write_text("Connected\n", encoding="utf-8")
            sb["desired_state"].write_text(json.dumps({"desired_connected": False}) + "\n", encoding="utf-8")
            sb["failure_flag"].touch()

            old_env = os.environ.copy()
            old_sys_net = supervisor.SYS_NET_DIR
            try:
                os.environ.update(
                    base_env(
                        sb,
                        DESIRED_STATE_FILE=str(sb["desired_state"]),
                        FAKE_CTL_STATE_FILE=str(state_file),
                        FAKE_DISCONNECT_SETS_STATE="1",
                    )
                )
                supervisor.SYS_NET_DIR = str(sb["tun_dir"].parent)
                runtime = supervisor.ExpressVPNRuntime()
                runtime._desired_state_file = sb["desired_state"]
                runtime._failure_flag = sb["failure_flag"]
                runtime._health_file = sb["health_file"]
                runtime.desired_connected = True
                runtime.last_connected = True
                runtime.vpn_failure_count = 2

                runtime.supervise_connection_once()
                ctl_lines = sb["ctl_log"].read_text(encoding="utf-8").splitlines()
                self.assertIn("disconnect", ctl_lines)
                self.assertFalse(any(line.startswith("connect ") for line in ctl_lines))
                self.assertFalse(runtime.desired_connected)
                self.assertFalse(runtime.last_connected)
                self.assertEqual(runtime.vpn_failure_count, 0)
                self.assertFalse(sb["failure_flag"].exists())

                # Stale tun0 with Disconnected state still invokes disconnect and clears failure state.
                sb["ctl_log"].write_text("", encoding="utf-8")
                sb["failure_flag"].touch()
                runtime.vpn_failure_count = 1
                runtime.supervise_connection_once()
                ctl_lines = sb["ctl_log"].read_text(encoding="utf-8").splitlines()
                self.assertIn("disconnect", ctl_lines)
                self.assertFalse(runtime.last_connected)
                self.assertEqual(runtime.vpn_failure_count, 0)
                self.assertFalse(sb["failure_flag"].exists())

                # Already disconnected with no tun0 does not call disconnect.
                sb["tun_dir"].rmdir()
                sb["ctl_log"].write_text("", encoding="utf-8")
                runtime.supervise_connection_once()
                ctl_lines = sb["ctl_log"].read_text(encoding="utf-8").splitlines()
                self.assertNotIn("disconnect", ctl_lines)
                self.assertFalse(runtime.last_connected)

                # If disconnect fails while still Connected, keep last_connected=True
                # and do not clear failure state.
                state_file.write_text("Connected\n", encoding="utf-8")
                sb["tun_dir"].mkdir(parents=True, exist_ok=True)
                sb["failure_flag"].touch()
                runtime.vpn_failure_count = 2
                os.environ["FAKE_CTL_DISCONNECT_FAIL"] = "1"
                runtime.supervise_connection_once()
                self.assertTrue(runtime.last_connected)
                self.assertEqual(runtime.vpn_failure_count, 2)
                self.assertTrue(sb["failure_flag"].exists())
            finally:
                supervisor.SYS_NET_DIR = old_sys_net
                os.environ.clear()
                os.environ.update(old_env)

    def test_supervise_connection_once_guards_disconnect_race(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            state_file = sb["tmp"] / "ctl_state"
            state_file.write_text("Disconnected\n", encoding="utf-8")
            sb["desired_state"].write_text(json.dumps({"desired_connected": True, "target": "smart"}) + "\n", encoding="utf-8")

            old_env = os.environ.copy()
            old_sys_net = supervisor.SYS_NET_DIR
            try:
                os.environ.update(
                    base_env(
                        sb,
                        DESIRED_STATE_FILE=str(sb["desired_state"]),
                        FAKE_CTL_STATE_FILE=str(state_file),
                        FAKE_DISCONNECT_SETS_STATE="1",
                    )
                )
                supervisor.SYS_NET_DIR = str(sb["tun_dir"].parent)

                # Case 1: desired_connected flips false after initial sync, before connect_region.
                runtime = supervisor.ExpressVPNRuntime()
                runtime._desired_state_file = sb["desired_state"]
                runtime._failure_flag = sb["failure_flag"]
                runtime._health_file = sb["health_file"]
                runtime.desired_connected = True
                connect_calls: list[str] = []
                orig_check = runtime.check_connected

                def check_and_flip() -> bool:
                    res = orig_check()
                    sb["desired_state"].write_text(
                        json.dumps({"desired_connected": False, "target": "smart"}) + "\n",
                        encoding="utf-8",
                    )
                    return res

                runtime.check_connected = check_and_flip  # type: ignore[method-assign]
                runtime.connect_region = lambda region: (connect_calls.append(region) or (0, region))  # type: ignore[method-assign]
                runtime.supervise_connection_once()
                self.assertEqual(connect_calls, [])
                self.assertFalse(runtime.desired_connected)
                self.assertFalse(runtime.last_connected)

                # Case 2: desired_connected flips false during connect_region; supervisor
                # immediately disconnects without applying network rules or leaving connected=True.
                sb["desired_state"].write_text(json.dumps({"desired_connected": True, "target": "smart"}) + "\n", encoding="utf-8")
                sb["ctl_log"].write_text("", encoding="utf-8")
                runtime2 = supervisor.ExpressVPNRuntime()
                runtime2._desired_state_file = sb["desired_state"]
                runtime2._failure_flag = sb["failure_flag"]
                runtime2._health_file = sb["health_file"]
                runtime2.desired_connected = True
                rules_applied = False

                def fake_connect(region: str) -> tuple[int, str]:
                    state_file.write_text("Connected\n", encoding="utf-8")
                    sb["tun_dir"].mkdir(parents=True, exist_ok=True)
                    sb["desired_state"].write_text(
                        json.dumps({"desired_connected": False, "target": region}) + "\n",
                        encoding="utf-8",
                    )
                    return 0, region

                def fake_rules(*, strict_lock: bool = False) -> None:
                    nonlocal rules_applied
                    rules_applied = True

                runtime2.connect_region = fake_connect  # type: ignore[method-assign]
                runtime2.apply_network_rules_after_connect = fake_rules  # type: ignore[method-assign]
                runtime2.supervise_connection_once()
                self.assertFalse(rules_applied)
                self.assertFalse(runtime2.desired_connected)
                self.assertFalse(runtime2.last_connected)
                self.assertIn("disconnect", sb["ctl_log"].read_text(encoding="utf-8").splitlines())
            finally:
                supervisor.SYS_NET_DIR = old_sys_net
                os.environ.clear()
                os.environ.update(old_env)

    def test_supervise_loop_enforces_disconnect_promptly_on_long_interval(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            sb["tun_dir"].mkdir(parents=True, exist_ok=True)
            state_file = sb["tmp"] / "ctl_state"
            state_file.write_text("Connected\n", encoding="utf-8")
            env = base_env(
                sb,
                DESIRED_STATE_FILE=str(sb["desired_state"]),
                FAKE_CTL_STATE_FILE=str(state_file),
                FAKE_CTL_CONNECT_SET_CONNECTED="1",
                FAKE_DISCONNECT_SETS_STATE="1",
                CONNECTION_CHECK_INTERVAL="30.0",
                SERVICE_RESTART_BACKOFF_BASE="0.1",
            )
            proc = subprocess.Popen(
                ["bash", str(sb["expressvpn"] / "start.sh")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(
                    wait_until(
                        lambda: sb["health_file"].exists()
                        and json.loads(sb["health_file"].read_text())["vpn"]["desired_connected"] is True
                        and json.loads(sb["health_file"].read_text())["vpn"]["connected"] is True,
                        timeout=5.0,
                    )
                )
                sb["ctl_log"].write_text("", encoding="utf-8")
                # Flip desired state to false while tunnel stays Connected (simulating race).
                sb["desired_state"].write_text(
                    json.dumps({"desired_connected": False, "target": "smart"}) + "\n",
                    encoding="utf-8",
                )
                enforced = wait_until(
                    lambda: sb["health_file"].exists()
                    and json.loads(sb["health_file"].read_text())["vpn"]["desired_connected"] is False
                    and json.loads(sb["health_file"].read_text())["vpn"]["connected"] is False
                    and "disconnect" in sb["ctl_log"].read_text(encoding="utf-8").splitlines(),
                    timeout=3.0,
                )
                self.assertTrue(enforced, "expected supervisor loop to enforce disconnect promptly")
                self.assertNotIn("connect ", sb["ctl_log"].read_text(encoding="utf-8"))
            finally:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, msg=out + err)
            self.assertIn("Desired VPN state is disconnected while tunnel is active; disconnecting.", out)

    def test_supervise_loop_throttles_daemon_checks_and_health_writes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            state_dir = Path(td)
            env = {
                "CONNECTION_CHECK_INTERVAL": "30.0",
                "SERVICE_RESTART_BACKOFF_BASE": "0.2",
                "SERVICE_RESTART_MAX_BACKOFF": "1.0",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                rt = supervisor.ExpressVPNRuntime()
                rt._failure_flag = state_dir / "reconnect-failure.flag"
                rt._health_file = state_dir / "service-health.json"

                clock = [100.0]
                ticks: list[float] = []
                daemon_calls = 0
                conn_calls = 0
                write_calls = 0

                class FakeProc:
                    returncode = None

                    def poll(self) -> None:
                        return None

                svc = supervisor.ManagedService(
                    name="socks",
                    launcher=lambda: (FakeProc(), None),
                )
                svc.proc = FakeProc()  # type: ignore[assignment]
                svc.started_at = clock[0]

                def fake_check(now: float | None = None) -> None:
                    ticks.append(now if now is not None else clock[0])
                    if len(ticks) == 5:
                        # Simulate a child restart between daemon checks.
                        svc.restarts = 1

                def fake_wait(timeout: float) -> bool:
                    clock[0] += timeout
                    if len(ticks) >= 10:
                        rt.stop_event.set()
                    return rt.stop_event.is_set()

                def fake_check_daemon() -> bool:
                    nonlocal daemon_calls
                    daemon_calls += 1
                    return True

                def fake_conn() -> None:
                    nonlocal conn_calls
                    conn_calls += 1

                real_write = rt.write_health_status

                def counting_write(*, force_unhealthy: bool = False) -> None:
                    nonlocal write_calls
                    write_calls += 1
                    real_write(force_unhealthy=force_unhealthy)

                rt.services.append(svc)
                with (
                    mock.patch.object(svc, "check", side_effect=fake_check),
                    mock.patch.object(rt, "check_daemon", side_effect=fake_check_daemon),
                    mock.patch.object(rt, "supervise_connection_once", side_effect=fake_conn),
                    mock.patch.object(rt, "write_health_status", side_effect=counting_write),
                    mock.patch.object(supervisor.time, "monotonic", side_effect=lambda: clock[0]),
                    mock.patch.object(rt.stop_event, "wait", side_effect=fake_wait),
                ):
                    rt.supervise_loop()

                # Fast child supervision ran on every tick.
                self.assertEqual(len(ticks), 10)
                # Daemon check and connection check ran only once during the 1s window (interval=30s).
                self.assertEqual(daemon_calls, 1)
                self.assertEqual(conn_calls, 1)
                # Health JSON wrote once initially and once when socks restarted.
                self.assertEqual(write_calls, 2)
                self.assertTrue(rt._health_file.exists())
                health = json.loads(rt._health_file.read_text(encoding="utf-8"))
                self.assertEqual(health["services"]["socks"]["restarts"], 1)

    def test_supervise_loop_bounds_daemon_failure_logging_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            state_dir = Path(td)
            env = {
                "CONNECTION_CHECK_INTERVAL": "30.0",
                "SERVICE_RESTART_BACKOFF_BASE": "0.5",
                "SERVICE_RESTART_MAX_BACKOFF": "2.0",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                rt = supervisor.ExpressVPNRuntime()
                rt._failure_flag = state_dir / "reconnect-failure.flag"
                rt._health_file = state_dir / "service-health.json"
                rt._init_service_name = "expressvpn-service"

                clock = [100.0]
                end_time = clock[0] + 4.0
                daemon_up = False
                daemon_checks = 0
                start_attempts = 0
                write_calls = 0
                messages: list[str] = []

                def fake_wait(timeout: float) -> bool:
                    clock[0] += timeout
                    if clock[0] >= end_time:
                        rt.stop_event.set()
                    return rt.stop_event.is_set()

                def fake_check_daemon() -> bool:
                    nonlocal daemon_checks
                    daemon_checks += 1
                    return daemon_up

                def fake_run_cmd(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                    nonlocal start_attempts, daemon_up
                    start_attempts += 1
                    if start_attempts < 3:
                        return subprocess.CompletedProcess(argv, 1, "", "start failed")
                    daemon_up = True
                    return subprocess.CompletedProcess(argv, 0, "started", "")

                real_write = rt.write_health_status

                def counting_write(*, force_unhealthy: bool = False) -> None:
                    nonlocal write_calls
                    write_calls += 1
                    real_write(force_unhealthy=force_unhealthy)

                with (
                    mock.patch.object(rt, "check_daemon", side_effect=fake_check_daemon),
                    mock.patch.object(rt, "supervise_connection_once"),
                    mock.patch.object(rt, "write_health_status", side_effect=counting_write),
                    mock.patch.object(supervisor, "_run_cmd", side_effect=fake_run_cmd),
                    mock.patch.object(supervisor, "log", side_effect=messages.append),
                    mock.patch.object(supervisor.time, "monotonic", side_effect=lambda: clock[0]),
                    mock.patch.object(rt.stop_event, "wait", side_effect=fake_wait),
                ):
                    rt.supervise_loop()

                transition_logs = [m for m in messages if m == "VPN daemon check failed; attempting recovery."]
                self.assertEqual(len(transition_logs), 1, msg=messages)
                self.assertEqual(start_attempts, 3, msg=messages)
                # 3 failed checks on outage/backoff attempts + 1 verification check after start succeeded.
                self.assertEqual(daemon_checks, 4)
                self.assertTrue(rt.daemon_status.running)
                self.assertEqual(rt.daemon_status.restarts, 1)
                self.assertEqual(rt.daemon_status.consecutive_failures, 0)
                # Writes only on state changes (failure #1, failure #2, recovered).
                self.assertEqual(write_calls, 3)

    def test_supervise_loop_periodic_health_write_and_daemon_self_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            state_dir = Path(td)
            env = {
                "CONNECTION_CHECK_INTERVAL": "1.0",
                "SERVICE_RESTART_BACKOFF_BASE": "0.5",
                "SERVICE_RESTART_MAX_BACKOFF": "2.0",
            }
            with mock.patch.dict(os.environ, env, clear=False):
                rt = supervisor.ExpressVPNRuntime()
                rt._failure_flag = state_dir / "reconnect-failure.flag"
                rt._health_file = state_dir / "service-health.json"
                rt._init_service_name = "expressvpn-service"

                clock = [100.0]
                end_time = clock[0] + 2.5
                write_calls = 0
                messages: list[str] = []

                def fake_wait(timeout: float) -> bool:
                    clock[0] += timeout
                    if clock[0] >= end_time:
                        rt.stop_event.set()
                    return rt.stop_event.is_set()

                def fake_check_daemon() -> bool:
                    # Down at t=0, comes back externally before the next backoff check.
                    return clock[0] >= 100.4

                def counting_write(*, force_unhealthy: bool = False) -> None:
                    nonlocal write_calls
                    write_calls += 1

                with (
                    mock.patch.object(rt, "check_daemon", side_effect=fake_check_daemon),
                    mock.patch.object(rt, "supervise_connection_once"),
                    mock.patch.object(rt, "write_health_status", side_effect=counting_write),
                    mock.patch.object(
                        supervisor,
                        "_run_cmd",
                        return_value=subprocess.CompletedProcess(["service"], 1, "", "boom"),
                    ),
                    mock.patch.object(supervisor, "log", side_effect=messages.append),
                    mock.patch.object(supervisor.time, "monotonic", side_effect=lambda: clock[0]),
                    mock.patch.object(rt.stop_event, "wait", side_effect=fake_wait),
                ):
                    rt.supervise_loop()

                self.assertIn("VPN daemon check failed; attempting recovery.", messages)
                self.assertIn("VPN daemon check recovered.", messages)
                self.assertTrue(rt.daemon_status.running)
                # Initial unhealthy (t=0), recovered (t=0.5), periodic refresh at t=1.5 (and t=2.5 if reached).
                self.assertGreaterEqual(write_calls, 3)
                self.assertLessEqual(write_calls, 4)

    def test_validate_metrics_path_rejects_traversal_collision_delimiters_and_links(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-mpath-") as td:
            root = Path(td)
            expr_dir = root / "expressvpn"
            www_dir = expr_dir / "www"
            outside_dir = root / "outside"
            expr_dir.mkdir(parents=True)
            www_dir.mkdir(parents=True)
            outside_dir.mkdir(parents=True)
            source = expr_dir / "metrics.cgi"
            source.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")

            for valid in ("/metrics.cgi", "/foo/bar.cgi", "/..metrics.cgi"):
                with self.subTest(valid=valid):
                    dest = supervisor._validate_metrics_path(valid, www_dir, source)
                    self.assertEqual(dest, (www_dir / valid.lstrip("/")).resolve())

            for invalid in (
                "",
                "metrics.cgi",
                "/metrics",
                "/../escaped.cgi",
                "/../metrics.cgi",
                "/foo/../bar.cgi",
                "/./metrics.cgi",
                "//metrics.cgi",
                "/?a.cgi",
                "/a.cgi?x=1",
                "/#a.cgi",
                r"/a\b.cgi",
                "/a\nb.cgi",
                "/a\rb.cgi",
                "/a\tb.cgi",
                "/a\x00b.cgi",
                "/a\x7fb.cgi",
            ):
                with self.subTest(invalid=invalid):
                    with contextlib.redirect_stdout(io.StringIO()):
                        with self.assertRaises(SystemExit) as ctx:
                            supervisor._validate_metrics_path(invalid, www_dir, source)
                    self.assertEqual(ctx.exception.code, 1)

            # Symlink directory escaping www_dir
            (www_dir / "escape_dir").symlink_to(outside_dir)
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    supervisor._validate_metrics_path("/escape_dir/bar.cgi", www_dir, source)
            self.assertEqual(ctx.exception.code, 1)

            # Dangling symlink escaping www_dir
            (www_dir / "dangling.cgi").symlink_to(outside_dir / "dangling.cgi")
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    supervisor._validate_metrics_path("/dangling.cgi", www_dir, source)
            self.assertEqual(ctx.exception.code, 1)

            # Symlink colliding with source metrics.cgi
            (www_dir / "src_link.cgi").symlink_to(source)
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    supervisor._validate_metrics_path("/src_link.cgi", www_dir, source)
            self.assertEqual(ctx.exception.code, 1)

            # Hardlink colliding with source metrics.cgi
            os.link(source, www_dir / "src_hard.cgi")
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    supervisor._validate_metrics_path("/src_hard.cgi", www_dir, source)
            self.assertEqual(ctx.exception.code, 1)

    def test_start_metrics_exporter_rejects_unsafe_paths_and_accepts_nested_path(self) -> None:
        for invalid in ("/../escaped.cgi", "/../metrics.cgi", "/?a.cgi", "/bad\npath.cgi"):
            with self.subTest(invalid=invalid):
                with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
                    sb = stage_sandbox(Path(td))
                    source = sb["expressvpn"] / "metrics.cgi"
                    original = source.read_text(encoding="utf-8")
                    res = subprocess.run(
                        ["bash", str(sb["expressvpn"] / "start.sh"), "true"],
                        env=base_env(
                            sb,
                            METRICS_PROMETHEUS="on",
                            METRICS_PORT="19796",
                            METRICS_PATH=invalid,
                        ),
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
                    self.assertNotIn("SameFileError", res.stdout + res.stderr)
                    self.assertNotIn("Traceback", res.stdout + res.stderr)
                    self.assertFalse((sb["expressvpn"] / "escaped.cgi").exists())
                    self.assertFalse((sb["expressvpn"] / "www").exists())
                    self.assertEqual(source.read_text(encoding="utf-8"), original)

        with tempfile.TemporaryDirectory(prefix="evpn-life-") as td:
            sb = stage_sandbox(Path(td))
            res = subprocess.run(
                ["bash", str(sb["expressvpn"] / "start.sh"), "true"],
                env=base_env(
                    sb,
                    METRICS_PROMETHEUS="on",
                    METRICS_PORT="19795",
                    METRICS_PATH="/foo/bar.cgi",
                ),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            nested_cgi = sb["expressvpn"] / "www" / "foo" / "bar.cgi"
            self.assertTrue(nested_cgi.is_file())
            self.assertTrue(os.access(nested_cgi, os.X_OK))


if __name__ == "__main__":
    unittest.main()
