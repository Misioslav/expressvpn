#!/usr/bin/env python3
"""Credential-free local SOCKS5 integration tests.

Starts the real runtime scripts in a sandbox with a local SOCKS5 test server
that mimics microsocks CLI/auth/whitelist/argv-scrubbing behavior. Uses only
loopback sockets and a local echo server; no external network or credentials.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Iterator

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from supervisor_lifecycle_test import _write_exec, base_env, stage_sandbox  # noqa: E402

SOCKS_SERVER = TESTS_DIR / "socks_test_server.py"
SECRET = "super-secret-socks-pw"


def wait_until(predicate: Any, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ConnectionError("unexpected eof")
        data += chunk
    return data


class EchoHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        while True:
            try:
                data = self.request.recv(4096)
            except OSError:
                return
            if not data:
                return
            self.request.sendall(data)


class EchoServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@contextlib.contextmanager
def running_echo_server() -> Iterator[int]:
    server = EchoServer(("127.0.0.1", 0), EchoHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def socks_greeting(port: int, methods: list[int]) -> tuple[socket.socket, bytes]:
    sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
    sock.settimeout(3.0)
    sock.sendall(bytes([5, len(methods), *methods]))
    return sock, _recv_exact(sock, 2)


def send_connect_request(sock: socket.socket, target_port: int) -> None:
    sock.sendall(bytes([5, 1, 0, 1]) + socket.inet_aton("127.0.0.1") + target_port.to_bytes(2, "big"))
    reply = _recv_exact(sock, 10)
    if reply[:2] != b"\x05\x00":
        raise AssertionError(f"expected CONNECT success, got {reply!r}")


def connect_noauth(port: int, target_port: int) -> socket.socket:
    sock, method = socks_greeting(port, [0x00])
    if method != b"\x05\x00":
        sock.close()
        raise AssertionError(f"expected no-auth method selection, got {method!r}")
    try:
        send_connect_request(sock, target_port)
    except Exception:
        sock.close()
        raise
    return sock


def connect_auth(port: int, target_port: int, username: str, password: str) -> socket.socket:
    sock, method = socks_greeting(port, [0x02])
    if method != b"\x05\x02":
        sock.close()
        raise AssertionError(f"expected user/pass method selection, got {method!r}")
    u = username.encode()
    pw = password.encode()
    sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(pw)]) + pw)
    auth_reply = _recv_exact(sock, 2)
    if auth_reply != b"\x01\x00":
        sock.close()
        raise AssertionError(f"authentication failed: {auth_reply!r}")
    try:
        send_connect_request(sock, target_port)
    except Exception:
        sock.close()
        raise
    return sock


def proxy_argv(pid: int) -> str:
    proc_path = Path(f"/proc/{pid}/cmdline")
    if proc_path.exists():
        return proc_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
    res = subprocess.run(
        ["ps", "-p", str(pid), "-o", "args="],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return res.stdout.strip()


class SocksIntegrationTests(unittest.TestCase):
    def _stage(self, td: str) -> dict[str, Path]:
        sb = stage_sandbox(Path(td))
        sb["tun_dir"].mkdir(parents=True, exist_ok=True)
        _write_exec(
            sb["bin"] / "microsocks",
            f"#!/usr/bin/env bash\nexec python3 '{SOCKS_SERVER}' \"$@\"\n",
        )
        return sb

    def _start(
        self,
        sb: dict[str, Path],
        *,
        socks_port: int,
        extra: dict[str, str] | None = None,
    ) -> tuple[subprocess.Popen[str], Path]:
        pid_file = sb["tmp"] / "socks.pid"
        env = base_env(
            sb,
            SOCKS="on",
            SOCKS_IP="127.0.0.1",
            SOCKS_PORT=str(socks_port),
            SOCKS_START_TIMEOUT="2.0",
            FAKE_MICROSOCKS_PID_FILE=str(pid_file),
        )
        if extra:
            env.update(extra)
        proc = subprocess.Popen(
            ["bash", str(sb["expressvpn"] / "start.sh")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        return proc, pid_file

    def _wait_ready(self, sb: dict[str, Path], pid_file: Path) -> None:
        self.assertTrue(
            wait_until(
                lambda: sb["health_file"].exists()
                and json.loads(sb["health_file"].read_text())["services"]["socks"]["running"]
                and pid_file.exists(),
                timeout=5.0,
            ),
            "expected SOCKS proxy to start and listen",
        )

    def _stop(self, proc: subprocess.Popen[str]) -> tuple[int, str, str]:
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=5)
        return proc.returncode, out, err

    def test_auth_connect_argv_scrub_and_secret_not_logged(self) -> None:
        with running_echo_server() as echo_port:
            with tempfile.TemporaryDirectory(prefix="evpn-socks-") as td:
                sb = self._stage(td)
                proc, pid_file = self._start(
                    sb,
                    socks_port=19881,
                    extra={
                        "SOCKS_USER": "alice",
                        "SOCKS_PASS": SECRET,
                        "SOCKS_LOGS": "false",
                    },
                )
                try:
                    self._wait_ready(sb, pid_file)
                    pid = int(pid_file.read_text(encoding="utf-8").strip())
                    self.assertNotIn(SECRET, proxy_argv(pid))

                    # Unauthenticated clients are rejected when credentials exist.
                    sock, method = socks_greeting(19881, [0x00])
                    self.assertEqual(method, b"\x05\xff")
                    sock.close()

                    # Wrong password is rejected.
                    sock, method = socks_greeting(19881, [0x02])
                    self.assertEqual(method, b"\x05\x02")
                    sock.sendall(b"\x01\x05alice\x05wrong")
                    self.assertEqual(_recv_exact(sock, 2), b"\x01\x01")
                    sock.close()

                    # Authenticated CONNECT reaches the local echo server.
                    conn = connect_auth(19881, echo_port, "alice", SECRET)
                    try:
                        conn.sendall(b"hello socks")
                        self.assertEqual(_recv_exact(conn, len(b"hello socks")), b"hello socks")
                    finally:
                        conn.close()

                    # Secret must not appear in logs or state files.
                    state_text = sb["health_file"].read_text(encoding="utf-8")
                    if sb["desired_state"].exists():
                        state_text += sb["desired_state"].read_text(encoding="utf-8")
                    self.assertNotIn(SECRET, state_text)
                finally:
                    rc, out, err = self._stop(proc)
                self.assertEqual(rc, 0, msg=out + err)
                self.assertNotIn(SECRET, out + err)

    def test_whitelist_bypasses_auth(self) -> None:
        with running_echo_server() as echo_port:
            with tempfile.TemporaryDirectory(prefix="evpn-socks-") as td:
                sb = self._stage(td)
                proc, pid_file = self._start(
                    sb,
                    socks_port=19882,
                    extra={
                        "SOCKS_USER": "alice",
                        "SOCKS_PASS": SECRET,
                        "SOCKS_WHITELIST": "127.0.0.1",
                    },
                )
                try:
                    self._wait_ready(sb, pid_file)
                    conn = connect_noauth(19882, echo_port)
                    try:
                        conn.sendall(b"bypass")
                        self.assertEqual(_recv_exact(conn, len(b"bypass")), b"bypass")
                    finally:
                        conn.close()
                finally:
                    rc, out, err = self._stop(proc)
                self.assertEqual(rc, 0, msg=out + err)
                self.assertNotIn(SECRET, out + err)

    def test_auth_once_caches_auth_per_source_ip(self) -> None:
        with running_echo_server() as echo_port:
            with tempfile.TemporaryDirectory(prefix="evpn-socks-") as td:
                sb = self._stage(td)
                proc, pid_file = self._start(
                    sb,
                    socks_port=19883,
                    extra={
                        "SOCKS_USER": "alice",
                        "SOCKS_PASS": SECRET,
                        "SOCKS_AUTH_ONCE": "true",
                    },
                )
                try:
                    self._wait_ready(sb, pid_file)
                    sock, method = socks_greeting(19883, [0x00])
                    self.assertEqual(method, b"\x05\xff")
                    sock.close()

                    conn = connect_auth(19883, echo_port, "alice", SECRET)
                    conn.close()

                    conn = connect_noauth(19883, echo_port)
                    try:
                        conn.sendall(b"cached")
                        self.assertEqual(_recv_exact(conn, len(b"cached")), b"cached")
                    finally:
                        conn.close()
                finally:
                    rc, out, err = self._stop(proc)
                self.assertEqual(rc, 0, msg=out + err)
                self.assertNotIn(SECRET, out + err)

    def test_dead_proxy_is_detected_restarted_and_never_logs_password(self) -> None:
        with tempfile.TemporaryDirectory(prefix="evpn-socks-") as td:
            sb = self._stage(td)
            proc, pid_file = self._start(
                sb,
                socks_port=19884,
                extra={
                    "SOCKS_USER": "alice",
                    "SOCKS_PASS": SECRET,
                    "SERVICE_RESTART_BACKOFF_BASE": "0.1",
                    "SERVICE_RESTART_MAX_BACKOFF": "0.3",
                    "CONNECTION_CHECK_INTERVAL": "0.2",
                },
            )
            try:
                self._wait_ready(sb, pid_file)
                first_pid = int(pid_file.read_text(encoding="utf-8").strip())
                os.kill(first_pid, signal.SIGKILL)
                self.assertTrue(
                    wait_until(
                        lambda: sb["health_file"].exists()
                        and json.loads(sb["health_file"].read_text())["services"]["socks"]["restarts"] >= 1,
                        timeout=5.0,
                    ),
                    "expected supervisor to detect dead SOCKS proxy and restart it",
                )
                self.assertTrue(
                    wait_until(
                        lambda: int(pid_file.read_text(encoding="utf-8").strip()) != first_pid,
                        timeout=3.0,
                    )
                )
            finally:
                rc, out, err = self._stop(proc)
            self.assertEqual(rc, 0, msg=out + err)
            self.assertIn("Service socks exited unexpectedly", out)
            self.assertIn("Restarted service socks", out)
            self.assertNotIn(SECRET, out + err)


if __name__ == "__main__":
    unittest.main()
