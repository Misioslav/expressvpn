#!/usr/bin/env python3
"""Credential-free tests for the metrics exporter and fallback server.

Uses staged copies of files/metrics.cgi and files/metrics-server.sh with their
container paths rewritten into a temporary root, plus fake sysfs, fake
expressvpnctl/ip binaries and local HTTP requests only.
"""

import os
import pathlib
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "files"
STATE_KEYS = [
    "last_state",
    "last_state_ts",
    "connected_since",
    "connect_attempts",
    "connect_failures",
    "state_changes",
    "last_rx_bytes",
    "last_tx_bytes",
    "last_net_ts",
]
INT_KEYS = [key for key in STATE_KEYS if key != "last_state"]

FAKE_CTL = """#!/usr/bin/env bash
if [[ -n "${FAKE_CTL_LOG:-}" ]]; then
  printf '%s\\n' "$*" >> "$FAKE_CTL_LOG"
fi
case "${1:-} ${2:-}" in
  "get connectionstate") printf '%s\\n' "${FAKE_CTL_CONNECTIONSTATE:-Connected}" ;;
  "get protocol") printf '%s\\n' "${FAKE_CTL_PROTOCOL:-lightwayudp}" ;;
  "get networklock") printf '%s\\n' "${FAKE_CTL_NETWORKLOCK:-true}" ;;
  "get vpnip") printf '%s\\n' "${FAKE_CTL_VPNIP:-10.8.0.2}" ;;
  "get pubip") printf '%s\\n' "${FAKE_CTL_PUBIP:-198.51.100.42}" ;;
  "get region") printf '%s\\n' "${FAKE_CTL_REGION:-germany-frankfurt-1}" ;;
  "status") printf '%s\\n' "${FAKE_CTL_STATUS_OUT:-Connected to Germany - Frankfurt - 1}" ;;
  *) : ;;
esac
"""

FAKE_IP = """#!/usr/bin/env bash
if [[ "${1:-}" == "-o" && "${2:-}" == "link" && "${3:-}" == "show" ]]; then
  printf '%s\\n' "${FAKE_IP_LINKS:-}"
fi
exit 0
"""


def stage_file(source: pathlib.Path, target: pathlib.Path, replacements):
    pattern = re.compile("|".join(re.escape(key) for key, _ in replacements))
    mapping = dict(replacements)
    text = source.read_text(encoding="utf-8")
    target.write_text(pattern.sub(lambda match: mapping[match.group(0)], text), encoding="utf-8")
    target.chmod(source.stat().st_mode)


def parse_state(path: pathlib.Path):
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()
    return result


class MetricsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="expressvpn-metrics-test-")
        self.tmp = pathlib.Path(self.tmp_obj.name)
        self.bin_dir = self.tmp / "bin"
        self.tmp_dir = self.tmp / "tmp"
        self.sys_net = self.tmp / "sys" / "class" / "net"
        self.expr_dir = self.tmp / "expressvpn"
        self.log_dir = self.tmp / "logs"
        for directory in (self.bin_dir, self.tmp_dir, self.sys_net, self.expr_dir, self.log_dir):
            directory.mkdir(parents=True, exist_ok=True)

        replacements = [
            ("/tmp/expressvpn-metrics.state", str(self.tmp_dir / "expressvpn-metrics.state")),
            ("/tmp/expressvpn-metrics.lock", str(self.tmp_dir / "expressvpn-metrics.lock")),
            ("/sys/class/net", str(self.sys_net)),
            ("/expressvpn", str(self.expr_dir)),
        ]
        stage_file(SRC_DIR / "metrics.cgi", self.expr_dir / "metrics.cgi", replacements)
        stage_file(SRC_DIR / "metrics-server.sh", self.expr_dir / "metrics-server.sh", replacements)

        self.ctl = self.bin_dir / "expressvpnctl"
        self.ctl.write_text(FAKE_CTL, encoding="utf-8")
        self.ctl.chmod(0o755)
        self.ip = self.bin_dir / "ip"
        self.ip.write_text(FAKE_IP, encoding="utf-8")
        self.ip.chmod(0o755)

        self.state_file = self.tmp_dir / "expressvpn-metrics.state"
        self.lock_path = self.tmp_dir / "expressvpn-metrics.lock"
        self.ctl_log = self.log_dir / "ctl.log"
        self.ctl_log.write_text("", encoding="utf-8")

    def tearDown(self):
        self.tmp_obj.cleanup()

    def env(self, **extra):
        env = os.environ.copy()
        env.pop("METRICS_VPN_IF", None)
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["FAKE_CTL_LOG"] = str(self.ctl_log)
        for key in list(env):
            if key.startswith("METRICS_") and key not in {
                "METRICS_VPN_IF",
                "METRICS_EXPECTED_PATH",
            }:
                env.pop(key, None)
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    def run_metrics(self, timeout=20, **extra_env):
        return subprocess.run(
            ["bash", str(self.expr_dir / "metrics.cgi")],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self.env(**extra_env),
        )

    def make_interface(self, name, rx=1000, tx=500, mtu=1500, operstate=None, carrier=None, flags=None):
        iface = self.sys_net / name
        stats = iface / "statistics"
        stats.mkdir(parents=True, exist_ok=True)
        values = {
            "rx_bytes": rx,
            "tx_bytes": tx,
            "rx_packets": 10,
            "tx_packets": 5,
            "rx_errors": 1,
            "tx_errors": 2,
            "rx_dropped": 3,
            "tx_dropped": 4,
        }
        for key, value in values.items():
            (stats / key).write_text(f"{value}\n", encoding="utf-8")
        (iface / "mtu").write_text(f"{mtu}\n", encoding="utf-8")
        if operstate is not None:
            (iface / "operstate").write_text(f"{operstate}\n", encoding="utf-8")
        if carrier is not None:
            (iface / "carrier").write_text(f"{carrier}\n", encoding="utf-8")
        if flags is not None:
            (iface / "flags").write_text(f"{flags}\n", encoding="utf-8")
        return iface

    def write_state_text(self, text):
        self.state_file.write_text(text, encoding="utf-8")

    def assert_no_lock_or_temp_files(self):
        self.assertFalse(self.lock_path.exists(), "lock path was not cleaned up")
        leftovers = list(self.tmp_dir.glob(".expressvpn-metrics-*"))
        self.assertEqual(leftovers, [], f"temporary state files were not cleaned up: {leftovers}")

    def metric_line_present(self, output, line):
        self.assertIn(line, output)

    def server_request(self, request, expected_path="/metrics.cgi", **extra_env):
        return subprocess.run(
            ["bash", str(self.expr_dir / "metrics-server.sh")],
            input=request,
            capture_output=True,
            text=True,
            timeout=20,
            env=self.env(METRICS_EXPECTED_PATH=expected_path, **extra_env),
        ).stdout


class LockAndStateTests(MetricsTestBase):
    def test_stale_lock_dead_owner_recovered_and_cleaned(self):
        self.make_interface("tun0", operstate="unknown", carrier="1")
        self.lock_path.mkdir()
        (self.lock_path / "owner.json").write_text(
            '{"pid": 999999, "ts": %f, "token": "dead"}' % time.time(), encoding="utf-8"
        )
        result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expressvpn_state_changes_total 1", result.stdout)
        self.assertTrue(self.state_file.is_file())
        self.assertIn("last_state=Connected", self.state_file.read_text(encoding="utf-8"))
        self.assert_no_lock_or_temp_files()

    def test_stale_lock_old_age_with_alive_pid_recovered(self):
        self.make_interface("tun0", operstate="up")
        self.lock_path.mkdir()
        (self.lock_path / "owner.json").write_text(
            '{"pid": %d, "ts": %f, "token": "old"}' % (os.getpid(), time.time() - 3600),
            encoding="utf-8",
        )
        result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expressvpn_state_changes_total 1", result.stdout)
        self.assertTrue(self.state_file.is_file())
        self.assert_no_lock_or_temp_files()

    def test_legacy_empty_lock_directory_recovered(self):
        self.make_interface("tun0", operstate="up")
        self.lock_path.mkdir()
        result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expressvpn_state_changes_total 1", result.stdout)
        self.assertTrue(self.state_file.is_file())
        self.assert_no_lock_or_temp_files()

    def test_live_lock_is_respected(self):
        self.make_interface("tun0", operstate="up")
        self.lock_path.mkdir()
        (self.lock_path / "owner.json").write_text(
            '{"pid": %d, "ts": %f, "token": "live"}' % (os.getpid(), time.time()),
            encoding="utf-8",
        )
        try:
            result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("expressvpn_connection_status 1", result.stdout)
            self.assertFalse(self.state_file.exists(), "live lock owner's state must not be overwritten")
            self.assertTrue(self.lock_path.is_dir(), "live lock must not be stolen")
        finally:
            shutil.rmtree(self.lock_path, ignore_errors=True)

    def test_concurrent_scrapes_do_not_corrupt_state_or_deadlock(self):
        self.make_interface("tun0", operstate="unknown", carrier="1")
        self.write_state_text(
            "last_state=Disconnected\n"
            "last_state_ts=100\n"
            "connected_since=0\n"
            "connect_attempts=1\n"
            "connect_failures=1\n"
            "state_changes=1\n"
            "last_rx_bytes=0\n"
            "last_tx_bytes=0\n"
            "last_net_ts=0\n"
        )
        env = self.env(FAKE_CTL_CONNECTIONSTATE="Connected")
        procs = [
            subprocess.Popen(
                ["bash", str(self.expr_dir / "metrics.cgi")],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(8)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, err)
            self.assertIn("Content-Type: text/plain; version=0.0.4", out)
            self.assertIn("expressvpn_connection_status 1", out)
            self.assertIn('expressvpn_vpn_interface_info{interface="tun0"} 1', out)
        state = parse_state(self.state_file)
        self.assertEqual(set(state), set(STATE_KEYS))
        self.assertEqual(state["last_state"], "Connected")
        self.assertEqual(int(state["state_changes"]), 2)
        for key in INT_KEYS:
            self.assertGreaterEqual(int(state[key]), 0)
        self.assert_no_lock_or_temp_files()

    def test_missing_partial_and_corrupt_state_reset_safely(self):
        self.make_interface("tun0", operstate="up")

        result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expressvpn_state_changes_total 1", result.stdout)
        self.assertEqual(set(parse_state(self.state_file)), set(STATE_KEYS))

        self.state_file.write_text(
            "last_state=Connected\n"
            "connect_attempts=not-a-number\n"
            "state_changes=-4\n"
            "partial-without-separator\n",
            encoding="utf-8",
        )
        result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expressvpn_connect_attempts_total 0", result.stdout)
        self.assertIn("expressvpn_state_changes_total 0", result.stdout)
        state = parse_state(self.state_file)
        self.assertEqual(set(state), set(STATE_KEYS))
        for key in INT_KEYS:
            self.assertGreaterEqual(int(state[key]), 0)

        self.state_file.write_bytes(b"\x00\xffcorrupt-state\nnot=valid=state\nstate_changes=oops\n")
        result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expressvpn_connection_status 1", result.stdout)
        state = parse_state(self.state_file)
        self.assertEqual(set(state), set(STATE_KEYS))
        for key in INT_KEYS:
            self.assertGreaterEqual(int(state[key]), 0)
        self.assert_no_lock_or_temp_files()

    def test_atomic_state_replacement_and_no_partial_reads(self):
        self.make_interface("tun0", operstate="up")
        first = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(first.returncode, 0, first.stderr)
        inode_before = self.state_file.stat().st_ino

        errors = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    data = self.state_file.read_text(encoding="utf-8")
                except FileNotFoundError:
                    errors.append("state file disappeared")
                    return
                for line in data.splitlines():
                    if "=" not in line:
                        errors.append(f"partial line: {line!r}")
                        return
                if set(parse_state(self.state_file)) != set(STATE_KEYS):
                    errors.append("incomplete state keys observed")
                    return

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            second = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Disconnected")
            self.assertEqual(second.returncode, 0, second.stderr)
        finally:
            stop.set()
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertNotEqual(self.state_file.stat().st_ino, inode_before)
        self.assert_no_lock_or_temp_files()


class InterfaceAndRateTests(MetricsTestBase):
    def test_operstate_unknown_with_carrier_or_flags_up(self):
        iface = self.make_interface("tun0", rx=1234, tx=567, mtu=1400, operstate="unknown", carrier="1")
        result = self.run_metrics()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('expressvpn_vpn_interface_info{interface="tun0"} 1', result.stdout)
        self.assertIn('expressvpn_vpn_interface_up{interface="tun0"} 1', result.stdout)
        self.assertIn('expressvpn_vpn_interface_mtu_bytes{interface="tun0"} 1400', result.stdout)
        self.assertIn('expressvpn_network_rx_bytes_total{interface="tun0"} 1234', result.stdout)
        self.assertIn('expressvpn_network_tx_bytes_total{interface="tun0"} 567', result.stdout)
        self.assertIn('expressvpn_network_rx_bytes_per_second{interface="tun0"} 0', result.stdout)
        self.assertIn('expressvpn_network_tx_bytes_per_second{interface="tun0"} 0', result.stdout)

        (iface / "carrier").unlink()
        (iface / "flags").write_text("0x1\n", encoding="utf-8")
        result = self.run_metrics()
        self.assertIn('expressvpn_vpn_interface_up{interface="tun0"} 1', result.stdout)

        (iface / "carrier").write_text("0\n", encoding="utf-8")
        result = self.run_metrics()
        self.assertIn('expressvpn_vpn_interface_up{interface="tun0"} 0', result.stdout)

        (iface / "carrier").write_text("1\n", encoding="utf-8")
        (iface / "operstate").write_text("down\n", encoding="utf-8")
        result = self.run_metrics()
        self.assertIn('expressvpn_vpn_interface_up{interface="tun0"} 0', result.stdout)

        (iface / "operstate").write_text("unknown\n", encoding="utf-8")
        (iface / "carrier").unlink()
        (iface / "flags").unlink()
        result = self.run_metrics()
        self.assertIn('expressvpn_vpn_interface_up{interface="tun0"} 0', result.stdout)

    def test_absent_interface_emits_empty_zero_metrics(self):
        result = self.run_metrics(FAKE_IP_LINKS="1: lo: <LOOPBACK>\n2: eth0: <BROADCAST>")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('expressvpn_vpn_interface_info{interface=""} 0', result.stdout)
        self.assertIn('expressvpn_vpn_interface_up{interface=""} 0', result.stdout)
        self.assertIn('expressvpn_vpn_interface_mtu_bytes{interface=""} 0', result.stdout)
        self.assertNotIn("expressvpn_network_rx_bytes_total", result.stdout)

        result = self.run_metrics(METRICS_VPN_IF="tun9")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('expressvpn_vpn_interface_info{interface=""} 0', result.stdout)
        self.assertNotIn("expressvpn_network_rx_bytes_total", result.stdout)

    def test_metrics_vpn_if_selection_and_autodetection(self):
        self.make_interface("tun0", rx=100, tx=10, operstate="up")
        self.make_interface("tun1", rx=200, tx=20, operstate="up")

        result = self.run_metrics(METRICS_VPN_IF="tun1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('expressvpn_vpn_interface_info{interface="tun1"} 1', result.stdout)
        self.assertIn('expressvpn_network_rx_bytes_total{interface="tun1"} 200', result.stdout)
        self.assertNotIn('expressvpn_network_rx_bytes_total{interface="tun0"}', result.stdout)

        result = self.run_metrics()
        self.assertIn('expressvpn_vpn_interface_info{interface="tun0"} 1', result.stdout)
        self.assertIn('expressvpn_network_rx_bytes_total{interface="tun0"} 100', result.stdout)

        shutil.rmtree(self.sys_net / "tun0")
        result = self.run_metrics(FAKE_IP_LINKS="1: lo: <LOOPBACK>\n5: tun1: <POINTOPOINT> mtu 1500")
        self.assertIn('expressvpn_vpn_interface_info{interface="tun1"} 1', result.stdout)
        self.assertIn('expressvpn_network_rx_bytes_total{interface="tun1"} 200', result.stdout)

    def test_rate_metrics_from_persisted_counters(self):
        self.make_interface("tun0", rx=1000, tx=500, operstate="up")
        now = int(time.time())
        self.write_state_text(
            f"last_state=Connected\n"
            f"last_state_ts={now - 60}\n"
            f"connected_since={now - 60}\n"
            f"connect_attempts=0\n"
            f"connect_failures=0\n"
            f"state_changes=1\n"
            f"last_rx_bytes=800\n"
            f"last_tx_bytes=300\n"
            f"last_net_ts={now - 10}\n"
        )
        result = self.run_metrics(FAKE_CTL_CONNECTIONSTATE="Connected")
        self.assertEqual(result.returncode, 0, result.stderr)
        rx_match = re.search(r'expressvpn_network_rx_bytes_per_second\{interface="tun0"\} ([0-9.]+)', result.stdout)
        tx_match = re.search(r'expressvpn_network_tx_bytes_per_second\{interface="tun0"\} ([0-9.]+)', result.stdout)
        self.assertIsNotNone(rx_match)
        self.assertIsNotNone(tx_match)
        self.assertGreater(float(rx_match.group(1)), 0.0)
        self.assertGreater(float(tx_match.group(1)), 0.0)
        self.assertRegex(rx_match.group(1), r"^[0-9]+\.[0-9]{2}$")
        state = parse_state(self.state_file)
        self.assertEqual(state["last_rx_bytes"], "1000")
        self.assertEqual(state["last_tx_bytes"], "500")


class MetricsServerTests(MetricsTestBase):
    def test_metrics_cgi_rejects_non_get_without_httpd(self):
        self.make_interface("tun0", operstate="up")
        result = self.run_metrics(REQUEST_METHOD="POST")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Status: 405 Method Not Allowed", result.stdout)
        self.assertIn("method not allowed", result.stdout)
        self.assertNotIn("expressvpn_connection_status", result.stdout)
        self.assertFalse(self.state_file.exists())

    def test_fallback_server_configured_path_and_metrics_alias(self):
        self.make_interface("tun0", operstate="unknown", carrier="1")
        get_custom = "GET /custom.cgi HTTP/1.1\r\nHost: localhost\r\n\r\n"
        get_alias = "GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n"
        get_query = "GET /metrics?x=1 HTTP/1.1\r\nHost: localhost\r\n\r\n"
        get_other = "GET /metrics.cgi HTTP/1.1\r\nHost: localhost\r\n\r\n"
        get_nope = "GET /nope HTTP/1.1\r\nHost: localhost\r\n\r\n"
        post_alias = "POST /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n"

        for request in (get_custom, get_alias, get_query):
            response = self.server_request(request, expected_path="/custom.cgi")
            self.assertIn("HTTP/1.1 200 OK", response)
            normalized = response.replace("\r\n", "\n")
            header, body = normalized.split("\n\n", 1)
            self.assertIn("Content-Type: text/plain; version=0.0.4", header)
            self.assertIn("expressvpn_connection_status 1", body)
            self.assertNotIn("Content-Type:", body)

        self.assertIn("HTTP/1.1 404 Not Found", self.server_request(get_other, expected_path="/custom.cgi"))
        self.assertIn("HTTP/1.1 404 Not Found", self.server_request(get_nope, expected_path="/custom.cgi"))
        self.assertIn("HTTP/1.1 405 Method Not Allowed", self.server_request(post_alias, expected_path="/custom.cgi"))

        for invalid_path in (
            "/metrics",
            "metrics.cgi",
            "/custom.txt",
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
            "/a\x7fb.cgi",
        ):
            with self.subTest(invalid_path=invalid_path):
                response = self.server_request(get_alias, expected_path=invalid_path)
                self.assertIn("HTTP/1.1 500 Internal Server Error", response)
                self.assertIn("invalid metrics path configuration", response)

        for valid_path in ("/foo/bar.cgi", "/..metrics.cgi"):
            with self.subTest(valid_path=valid_path):
                response = self.server_request(
                    f"GET {valid_path} HTTP/1.1\r\nHost: localhost\r\n\r\n",
                    expected_path=valid_path,
                )
                self.assertIn("HTTP/1.1 200 OK", response)
                self.assertIn("expressvpn_connection_status 1", response)

    def test_fallback_server_returns_500_when_generator_fails(self):
        self.make_interface("tun0", operstate="up")
        script = self.expr_dir / "metrics.cgi"
        backup = self.expr_dir / "metrics.cgi.bak"
        script.rename(backup)
        try:
            response = self.server_request(
                "GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n", expected_path="/metrics.cgi"
            )
            self.assertIn("HTTP/1.1 500 Internal Server Error", response)
            self.assertIn("failed to generate metrics", response)
        finally:
            backup.rename(script)

    def test_busybox_httpd_serves_configured_cgi_path(self):
        busybox = shutil.which("busybox")
        if not busybox:
            self.skipTest("busybox not installed on test host")
        self.make_interface("tun0", operstate="unknown", carrier="1")
        www = self.tmp / "www"
        www.mkdir()
        target = www / "custom.cgi"
        shutil.copy2(self.expr_dir / "metrics.cgi", target)
        target.chmod(0o755)
        (www / "httpd.conf").write_text("*.cgi:/bin/bash\n", encoding="utf-8")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        proc = subprocess.Popen(
            [busybox, "httpd", "-f", "-p", f"127.0.0.1:{port}", "-h", str(www), "-c", str(www / "httpd.conf")],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self.env(),
        )
        try:
            deadline = time.monotonic() + 5.0
            ready = False
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        ready = True
                        break
                except OSError:
                    time.sleep(0.05)
            self.assertTrue(ready, "busybox httpd did not start")
            import http.client

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/custom.cgi")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                self.assertEqual(resp.status, 200)
                self.assertIn("expressvpn_connection_status 1", body)
                self.assertIn('expressvpn_vpn_interface_up{interface="tun0"} 1', body)
            finally:
                conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("POST", "/custom.cgi")
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                self.assertEqual(resp.status, 405)
                self.assertIn("method not allowed", body)
                self.assertNotIn("expressvpn_connection_status", body)
            finally:
                conn.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
