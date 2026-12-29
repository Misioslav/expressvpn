#!/usr/bin/env python3
"""Non-production runtime modernization spike prototype (Python 3 stdlib only).

Demonstrates four critical paths without an ExpressVPN account, credentials,
TUN device, or external network access:
  a) child process supervision, bounded restart backoff, and SIGTERM shutdown
  b) strict HTTP control parsing, Content-Length/body limits, fail-closed auth,
     and JSON error responses
  c) Prometheus metrics rendering with atomic state persistence and stale-lock
     recovery
  d) microsocks validation, -0 argv scrubbing, and startup-failure detection
"""

from __future__ import annotations

import argparse
import base64
import hmac
import http.client
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+ stdlib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]


MAX_REQUEST_LINE_BYTES = 4096
MAX_HEADER_COUNT = 64
MAX_HEADER_LINE_BYTES = 8192
MAX_TOTAL_HEADER_BYTES = 32768
MAX_BODY_BYTES = 65536


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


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


def read_cmdline(pid: int) -> str | None:
    proc_path = Path(f"/proc/{pid}/cmdline")
    if not proc_path.exists():
        return None
    raw = proc_path.read_bytes()
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# (a) Child process supervision & clean signal shutdown
# ---------------------------------------------------------------------------

def _supervisor_driver(workdir: Path) -> int:
    """Runs as a separate process so we can send it a real SIGTERM."""
    stop_event = threading.Event()
    pid_file = workdir / "child.pid"
    state_file = workdir / "events.jsonl"
    child_proc: subprocess.Popen[str] | None = None
    backoff = [0.05, 0.1, 0.2]
    attempts = 0
    restarts = 0
    crash_marker = workdir / "crashed_once"

    def record(event: str, **extra: Any) -> None:
        entry = {"ts": round(time.time(), 4), "event": event, **extra}
        with state_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def handle_signal(signum: int, _frame: Any) -> None:
        record("signal_received", signum=signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    child_code = (
        "import pathlib, signal, sys, time\n"
        "marker = pathlib.Path(sys.argv[1])\n"
        "ready = pathlib.Path(sys.argv[2])\n"
        "def _term(s, _f):\n"
        "    print('child_clean_exit', flush=True)\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, _term)\n"
        "if not marker.exists():\n"
        "    marker.write_text('1')\n"
        "    sys.exit(42)\n"
        "ready.write_text('1')\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )

    try:
        while not stop_event.is_set():
            if child_proc is None:
                attempts += 1
                child_proc = subprocess.Popen(
                    [sys.executable, "-c", child_code, str(crash_marker), str(workdir / "child_ready")],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                pid_file.write_text(str(child_proc.pid), encoding="utf-8")
                record("child_started", pid=child_proc.pid, attempt=attempts)

            rc = child_proc.poll()
            if rc is not None:
                record("child_exited", pid=child_proc.pid, returncode=rc)
                child_proc = None
                if stop_event.is_set():
                    break
                delay = backoff[min(restarts, len(backoff) - 1)]
                restarts += 1
                record("restart_backoff", delay_s=delay, restart=restarts)
                stop_event.wait(delay)
                continue

            stop_event.wait(0.05)
    finally:
        if child_proc is not None and child_proc.poll() is None:
            record("child_terminating", pid=child_proc.pid)
            child_proc.terminate()
            try:
                stdout, _ = child_proc.communicate(timeout=3.0)
            except subprocess.TimeoutExpired:
                child_proc.kill()
                stdout, _ = child_proc.communicate(timeout=2.0)
            record(
                "child_reaped",
                pid=child_proc.pid,
                returncode=child_proc.returncode,
                stdout=stdout.strip(),
            )
        if pid_file.exists():
            pid_file.unlink()
        record("supervisor_clean_exit")

    return 0


def check_supervision() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="spike-sup-") as tmp:
        workdir = Path(tmp)
        events_file = workdir / "events.jsonl"
        sup = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--_supervisor-driver", str(workdir)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Wait until the child has crashed once, restarted, and registered its SIGTERM handler.
        deadline = time.monotonic() + 5.0
        restarted = False
        ready_file = workdir / "child_ready"
        while time.monotonic() < deadline:
            if events_file.exists() and ready_file.exists():
                lines = [json.loads(line) for line in events_file.read_text().splitlines() if line.strip()]
                if sum(1 for e in lines if e["event"] == "child_started") >= 2:
                    restarted = True
                    break
            time.sleep(0.05)

        t0 = time.monotonic()
        sup.send_signal(signal.SIGTERM)
        rc = sup.wait(timeout=5.0)
        shutdown_ms = round((time.monotonic() - t0) * 1000, 1)

        events = [json.loads(line) for line in events_file.read_text().splitlines() if line.strip()]
        pid_file_removed = not (workdir / "child.pid").exists()
        crash_detected = any(e["event"] == "child_exited" and e["returncode"] == 42 for e in events)
        clean_child_exit = any(
            e["event"] == "child_reaped" and e["returncode"] == 0 and e.get("stdout") == "child_clean_exit"
            for e in events
        )
        ok = restarted and crash_detected and clean_child_exit and rc == 0 and pid_file_removed
        return {
            "ok": ok,
            "supervisor_exit": rc,
            "shutdown_ms": shutdown_ms,
            "crash_detected_rc42": crash_detected,
            "restarted_after_backoff": restarted,
            "clean_child_exit": clean_child_exit,
            "pid_file_removed": pid_file_removed,
            "event_count": len(events),
        }


# ---------------------------------------------------------------------------
# (b) Strict HTTP control parsing, fail-closed auth & JSON error responses
# ---------------------------------------------------------------------------

class AuthConfigError(Exception):
    pass


def load_auth_roles(config_path: Path | None, env_auth_type: str = "") -> list[dict[str, Any]]:
    if config_path is None or not config_path.exists():
        if env_auth_type == "none":
            return [{"name": "anonymous", "auth": "none", "routes": ["*"]}]
        if not env_auth_type:
            raise AuthConfigError("auth config missing and CONTROL_AUTH_TYPE not explicitly set")
        raise AuthConfigError(f"unsupported env auth type: {env_auth_type}")

    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise AuthConfigError(f"invalid TOML auth config: {exc}") from exc

    roles = data.get("roles")
    if not isinstance(roles, list) or len(roles) == 0:
        raise AuthConfigError("auth config must define a non-empty [[roles]] list")

    validated: list[dict[str, Any]] = []
    for idx, role in enumerate(roles):
        if not isinstance(role, dict):
            raise AuthConfigError(f"role[{idx}] must be a table")
        auth = role.get("auth", "")
        routes = role.get("routes", [])
        if auth not in {"basic", "apikey", "none"}:
            raise AuthConfigError(f"role[{idx}] has unsupported auth type {auth!r}")
        if auth == "basic" and (not role.get("username") or not role.get("password")):
            raise AuthConfigError(f"role[{idx}] basic auth requires username and password")
        if auth == "apikey" and not (role.get("apikey") or role.get("api_key")):
            raise AuthConfigError(f"role[{idx}] apikey auth requires apikey")
        if not isinstance(routes, list) or not all(isinstance(r, str) and r for r in routes):
            raise AuthConfigError(f"role[{idx}] routes must be a non-empty list of strings")
        validated.append(role)
    return validated


def make_control_handler(auth_state: dict[str, Any]):
    class ControlHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def send_json(self, status: int, payload: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _authorize(self, route_key: str) -> tuple[bool, int, dict[str, Any], dict[str, str] | None]:
            try:
                roles = load_auth_roles(auth_state["config_path"], auth_state.get("env_auth_type", ""))
            except AuthConfigError as exc:
                return False, 503, {"error": "auth_not_configured", "detail": str(exc)}, None

            auth_header = self.headers.get("Authorization", "")
            api_key_header = self.headers.get("X-API-Key", "")

            authenticated_role: dict[str, Any] | None = None
            for role in roles:
                kind = role["auth"]
                if kind == "none":
                    authenticated_role = role
                    break
                if kind == "apikey":
                    expected = role.get("apikey") or role.get("api_key") or ""
                    if api_key_header and hmac.compare_digest(api_key_header, expected):
                        authenticated_role = role
                        break
                if kind == "basic" and auth_header.startswith("Basic "):
                    try:
                        decoded = base64.b64decode(auth_header[6:].strip(), validate=True).decode("utf-8")
                    except Exception:
                        continue
                    user, sep, password = decoded.partition(":")
                    if sep and hmac.compare_digest(user, role["username"]) and hmac.compare_digest(password, role["password"]):
                        authenticated_role = role
                        break

            if authenticated_role is None:
                return False, 401, {"error": "authentication_required"}, {"WWW-Authenticate": 'Basic realm="expressvpn"'}

            routes = authenticated_role["routes"]
            if "*" not in routes and route_key not in routes:
                return False, 403, {"error": "forbidden", "route": route_key}, None

            return True, 200, {}, None

        def _read_bounded_body(self) -> tuple[bytes | None, int | None, dict[str, Any] | None]:
            cl_values = self.headers.get_all("Content-Length") or []
            if len(cl_values) == 0:
                return b"", None, None
            if len(cl_values) > 1:
                if len(set(v.strip() for v in cl_values)) > 1:
                    return None, 400, {"error": "conflicting_content_length"}
            raw = cl_values[0].strip()
            if not raw.isascii() or not raw.isdigit():
                return None, 400, {"error": "invalid_content_length", "value": raw}
            length = int(raw)
            if length > MAX_BODY_BYTES:
                return None, 413, {"error": "payload_too_large", "max_bytes": MAX_BODY_BYTES}
            data = self.rfile.read(length)
            if len(data) != length:
                return None, 400, {"error": "incomplete_body"}
            return data, None, None

        def _validate_request_limits(self) -> tuple[int | None, dict[str, Any] | None]:
            if len(self.raw_requestline) > MAX_REQUEST_LINE_BYTES:
                return 414, {"error": "request_line_too_long"}
            if len(self.headers) > MAX_HEADER_COUNT:
                return 431, {"error": "too_many_headers"}
            total_bytes = 0
            for k, v in self.headers.items():
                line_len = len(k) + len(v) + 4
                if line_len > MAX_HEADER_LINE_BYTES:
                    return 431, {"error": "header_too_large"}
                total_bytes += line_len
            if total_bytes > MAX_TOTAL_HEADER_BYTES:
                return 431, {"error": "headers_too_large"}
            return None, None

        def _handle(self) -> None:
            err_status, err_body = self._validate_request_limits()
            if err_status is not None and err_body is not None:
                self.send_json(err_status, err_body)
                return

            route_key = f"{self.command} {self.path}"
            allowed, status, auth_err, extra = self._authorize(route_key)
            if not allowed:
                self.send_json(status, auth_err, extra)
                return

            body, body_status, body_err = self._read_bounded_body()
            if body_status is not None and body_err is not None:
                self.send_json(body_status, body_err)
                return

            if self.path == "/v1/health":
                if self.command != "GET":
                    self.send_json(405, {"error": "method_not_allowed"})
                    return
                self.send_json(200, {"status": "ok"})
                return

            if self.path == "/v1/dnsleak":
                if self.command != "GET":
                    self.send_json(405, {"error": "method_not_allowed"})
                    return
                # Simulate an upstream dnsleak helper returning invalid JSON.
                try:
                    json.loads("{not-valid-json")
                except json.JSONDecodeError as exc:
                    self.send_json(502, {"error": "upstream_invalid_json", "detail": str(exc.msg)})
                    return

            if self.path == "/v1/connect":
                if self.command != "POST":
                    self.send_json(405, {"error": "method_not_allowed"})
                    return
                try:
                    payload = json.loads(body.decode("utf-8")) if body else {}
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.send_json(400, {"error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self.send_json(400, {"error": "json_object_required"})
                    return
                self.send_json(200, {"status": "accepted", "server": payload.get("server", "smart")})
                return

            self.send_json(404, {"error": "endpoint_not_found"})

        def do_GET(self) -> None:
            self._handle()

        def do_POST(self) -> None:
            self._handle()

        def do_DELETE(self) -> None:
            self._handle()

    return ControlHandler


def _http_req(port: int, method: str, path: str, headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
    try:
        conn.putrequest(method, path)
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        conn.endheaders()
        if body is not None:
            conn.send(body)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def _http_raw(port: int, payload: bytes) -> tuple[int, dict[str, Any]]:
    with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
        sock.sendall(payload)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    text = b"".join(chunks).decode("utf-8")
    head, _, body = text.partition("\r\n\r\n")
    status_code = int(head.splitlines()[0].split()[1])
    return status_code, json.loads(body)


def check_http() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="spike-http-") as tmp:
        workdir = Path(tmp)
        auth_state: dict[str, Any] = {"config_path": workdir / "missing.toml", "env_auth_type": ""}
        port = find_free_port()
        server = ThreadingHTTPServer(("127.0.0.1", port), make_control_handler(auth_state))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        results: dict[str, Any] = {}
        try:
            # 1. Missing auth config fails closed (503 JSON, never 200).
            st, body = _http_req(port, "GET", "/v1/health")
            results["missing_config"] = {"status": st, "error": body.get("error")}

            # 2. Empty roles = [] fails closed (503 JSON).
            empty_cfg = workdir / "empty.toml"
            empty_cfg.write_text("roles = []\n", encoding="utf-8")
            auth_state["config_path"] = empty_cfg
            st, body = _http_req(port, "GET", "/v1/health")
            results["empty_roles"] = {"status": st, "error": body.get("error")}

            # 3. Malformed TOML fails closed (503 JSON).
            bad_cfg = workdir / "bad.toml"
            bad_cfg.write_text("[[roles]\nbroken = \n", encoding="utf-8")
            auth_state["config_path"] = bad_cfg
            st, body = _http_req(port, "GET", "/v1/health")
            results["invalid_toml"] = {"status": st, "error": body.get("error")}

            # 4. Valid config (synthetic test token only, non-secret fixture).
            good_cfg = workdir / "good.toml"
            good_cfg.write_text(
                '[[roles]]\n'
                'name = "reader"\n'
                'auth = "apikey"\n'
                'apikey = "spike-dummy-key"\n'
                'routes = ["GET /v1/health", "GET /v1/dnsleak", "POST /v1/connect"]\n',
                encoding="utf-8",
            )
            auth_state["config_path"] = good_cfg
            auth_hdr = {"X-API-Key": "spike-dummy-key"}

            st, body = _http_req(port, "GET", "/v1/health")
            results["unauth_rejected"] = {"status": st, "error": body.get("error")}

            st, body = _http_req(port, "GET", "/v1/health", auth_hdr)
            results["auth_ok"] = {"status": st, "body": body}

            # 5. Route allowlist rejection (403).
            st, body = _http_req(port, "GET", "/v1/status", auth_hdr)
            results["route_forbidden"] = {"status": st, "error": body.get("error")}

            # 6. Malformed Content-Length: abc returns 400 JSON (does not crash).
            st, body = _http_raw(
                port,
                b"POST /v1/connect HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"X-API-Key: spike-dummy-key\r\n"
                b"Content-Length: abc\r\n"
                b"Connection: close\r\n\r\n",
            )
            results["bad_content_length"] = {"status": st, "error": body.get("error")}

            # 7. Oversized Content-Length returns 413 JSON.
            st, body = _http_raw(
                port,
                f"POST /v1/connect HTTP/1.1\r\n"
                f"Host: 127.0.0.1\r\n"
                f"X-API-Key: spike-dummy-key\r\n"
                f"Content-Length: {MAX_BODY_BYTES + 1}\r\n"
                f"Connection: close\r\n\r\n".encode("ascii"),
            )
            results["oversized_body"] = {"status": st, "error": body.get("error")}

            # 8. Upstream invalid JSON in /v1/dnsleak returns 502 JSON (never empty 200).
            st, body = _http_req(port, "GET", "/v1/dnsleak", auth_hdr)
            results["dnsleak_bad_json"] = {"status": st, "error": body.get("error")}

            # 9. Valid POST /v1/connect returns 200 JSON.
            st, body = _http_req(port, "POST", "/v1/connect", auth_hdr, b'{"server":"smart"}')
            results["connect_ok"] = {"status": st, "body": body}

            # 10. Wrong method on an authorized route returns 405 JSON.
            method_cfg = workdir / "method.toml"
            method_cfg.write_text(
                '[[roles]]\n'
                'name = "writer"\n'
                'auth = "apikey"\n'
                'apikey = "spike-dummy-key"\n'
                'routes = ["POST /v1/health"]\n',
                encoding="utf-8",
            )
            auth_state["config_path"] = method_cfg
            st, body = _http_req(port, "POST", "/v1/health", auth_hdr)
            results["wrong_method"] = {"status": st, "error": body.get("error")}

            # 11. Explicit none mode allows anonymous access.
            auth_state["config_path"] = workdir / "absent.toml"
            auth_state["env_auth_type"] = "none"
            st, body = _http_req(port, "GET", "/v1/health")
            results["explicit_none"] = {"status": st, "body": body}
        finally:
            server.shutdown()
            server.server_close()

        ok = (
            results["missing_config"]["status"] == 503
            and results["empty_roles"]["status"] == 503
            and results["invalid_toml"]["status"] == 503
            and results["unauth_rejected"]["status"] == 401
            and results["auth_ok"]["status"] == 200
            and results["route_forbidden"]["status"] == 403
            and results["bad_content_length"]["status"] == 400
            and results["oversized_body"]["status"] == 413
            and results["dnsleak_bad_json"]["status"] == 502
            and results["connect_ok"]["status"] == 200
            and results["wrong_method"]["status"] == 405
            and results["explicit_none"]["status"] == 200
        )
        return {"ok": ok, "cases": results}


# ---------------------------------------------------------------------------
# (c) Metrics rendering with atomic state persistence & stale-lock recovery
# ---------------------------------------------------------------------------

def _acquire_state_lock(lock_path: Path, stale_after_s: float = 10.0) -> tuple[bool, bool]:
    """Acquire owner-aware lock file. Returns (acquired, recovered_stale)."""
    recovered = False
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            payload = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")
            os.write(fd, payload)
            os.close(fd)
            return True, recovered
        except FileExistsError:
            try:
                meta = json.loads(lock_path.read_text(encoding="utf-8"))
                owner_pid = int(meta.get("pid", 0))
                lock_ts = float(meta.get("ts", 0))
            except Exception:
                owner_pid = 0
                lock_ts = 0.0
            age = time.time() - lock_ts if lock_ts > 0 else float("inf")
            if not pid_alive(owner_pid) or age > stale_after_s:
                try:
                    lock_path.unlink()
                    recovered = True
                    continue
                except FileNotFoundError:
                    continue
            return False, recovered
    return False, recovered


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".metrics-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def render_metrics(
    state_file: Path,
    lock_path: Path,
    connection_state: str,
    rx_bytes: int,
    tx_bytes: int,
    now_ts: float,
) -> tuple[str, dict[str, Any]]:
    acquired, recovered_stale = _acquire_state_lock(lock_path)
    state_corrupt_recovered = False
    state: dict[str, Any] = {
        "last_state": "",
        "last_state_ts": 0,
        "connected_since": 0,
        "connect_attempts": 0,
        "state_changes": 0,
        "last_rx_bytes": 0,
        "last_tx_bytes": 0,
        "last_net_ts": 0.0,
    }
    try:
        if state_file.exists():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
                else:
                    state_corrupt_recovered = True
            except json.JSONDecodeError:
                state_corrupt_recovered = True

        if acquired:
            if connection_state != state["last_state"]:
                state["state_changes"] = int(state["state_changes"]) + 1
                state["last_state_ts"] = int(now_ts)
            if connection_state == "Connected" and state["last_state"] != "Connected":
                state["connected_since"] = int(now_ts)
            if connection_state in {"Connecting", "Reconnecting"} and state["last_state"] != connection_state:
                state["connect_attempts"] = int(state["connect_attempts"]) + 1
            state["last_state"] = connection_state

        rx_rate = 0.0
        tx_rate = 0.0
        dt = now_ts - float(state["last_net_ts"])
        if float(state["last_net_ts"]) > 0 and dt > 0:
            rx_rate = max(0, rx_bytes - int(state["last_rx_bytes"])) / dt
            tx_rate = max(0, tx_bytes - int(state["last_tx_bytes"])) / dt

        if acquired:
            state["last_rx_bytes"] = rx_bytes
            state["last_tx_bytes"] = tx_bytes
            state["last_net_ts"] = now_ts
            _atomic_write_json(state_file, state)

        lines = [
            f"expressvpn_connection_status {1 if connection_state == 'Connected' else 0}",
            f'expressvpn_connection_state{{state="{connection_state}"}} 1',
            f"expressvpn_state_changes_total {state['state_changes']}",
            f"expressvpn_connect_attempts_total {state['connect_attempts']}",
            f'expressvpn_network_rx_bytes_total{{interface="tun0"}} {rx_bytes}',
            f'expressvpn_network_tx_bytes_total{{interface="tun0"}} {tx_bytes}',
            f'expressvpn_network_rx_bytes_per_second{{interface="tun0"}} {rx_rate:.2f}',
            f'expressvpn_network_tx_bytes_per_second{{interface="tun0"}} {tx_rate:.2f}',
        ]
        meta = {
            "lock_acquired": acquired,
            "recovered_stale_lock": recovered_stale,
            "recovered_corrupt_state": state_corrupt_recovered,
            "state_changes": state["state_changes"],
            "rx_rate": round(rx_rate, 2),
        }
        return "\n".join(lines) + "\n", meta
    finally:
        if acquired:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass


def check_metrics() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="spike-metrics-") as tmp:
        workdir = Path(tmp)
        state_file = workdir / "metrics.state"
        lock_file = workdir / "metrics.lock"

        # 1. Pre-create a stale lock referencing a dead PID.
        lock_file.write_text(json.dumps({"pid": 999999, "ts": time.time() - 120}), encoding="utf-8")
        # Also seed corrupt state to verify graceful recovery.
        state_file.write_text("{corrupt-json", encoding="utf-8")
        text1, meta1 = render_metrics(state_file, lock_file, "Connecting", 1000, 500, 1000.0)

        # 2. Second scrape advances state and computes rx/tx rates atomically.
        text2, meta2 = render_metrics(state_file, lock_file, "Connected", 3000, 900, 1010.0)

        # 3. Live lock (owned by our current PID) must NOT be stolen.
        lock_file.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8")
        _, meta3 = render_metrics(state_file, lock_file, "Disconnected", 4000, 1000, 1020.0)
        lock_file.unlink()

        ok = (
            meta1["lock_acquired"]
            and meta1["recovered_stale_lock"]
            and meta1["recovered_corrupt_state"]
            and meta2["state_changes"] == 2
            and meta2["rx_rate"] == 200.0
            and not meta3["lock_acquired"]
            and not meta3["recovered_stale_lock"]
            and "expressvpn_connection_status 1" in text2
            and 'expressvpn_network_rx_bytes_per_second{interface="tun0"} 200.00' in text2
        )
        return {
            "ok": ok,
            "scrape1_stale_and_corrupt": meta1,
            "scrape2_rate_and_transition": meta2,
            "scrape3_live_lock_respected": meta3,
            "sample_line_count": len(text1.splitlines()),
            "leftover_tmp_files": [p.name for p in workdir.glob(".metrics-*.tmp")],
        }


# ---------------------------------------------------------------------------
# (d) microsocks validation, -0 argv scrubbing & startup failure detection
# ---------------------------------------------------------------------------

def build_microsocks_args(
    *,
    user: str,
    password: str,
    auth_once: bool,
    whitelist: str,
    listen_ip: str,
    port: int,
    scrub_argv: bool = True,
) -> list[str]:
    norm_user = "" if user.strip().lower() == "none" else user
    norm_pass = "" if password.strip().lower() == "none" else password
    if bool(norm_user) != bool(norm_pass):
        raise ValueError("SOCKS_USER and SOCKS_PASS must both be set, or neither")
    if auth_once and not norm_user:
        raise ValueError("SOCKS_AUTH_ONCE=true requires SOCKS_USER and SOCKS_PASS")
    if whitelist and not norm_user:
        raise ValueError("SOCKS_WHITELIST requires SOCKS_USER and SOCKS_PASS")

    args: list[str] = []
    if scrub_argv:
        args.append("-0")
    if auth_once:
        args.append("-1")
    if whitelist:
        args.extend(["-w", whitelist])
    if norm_user:
        args.extend(["-u", norm_user, "-P", norm_pass])
    args.extend(["-i", listen_ip, "-p", str(port)])
    return args


def check_microsocks() -> dict[str, Any]:
    # Always verify preflight validation logic even if binary is absent.
    validation_errors: dict[str, str] = {}
    for label, kwargs in [
        ("auth_once_no_creds", {"user": "NONE", "password": "NONE", "auth_once": True, "whitelist": "", "listen_ip": "127.0.0.1", "port": 1080}),
        ("whitelist_no_creds", {"user": "", "password": "", "auth_once": False, "whitelist": "127.0.0.1", "listen_ip": "127.0.0.1", "port": 1080}),
        ("half_creds", {"user": "spike-user", "password": "", "auth_once": False, "whitelist": "", "listen_ip": "127.0.0.1", "port": 1080}),
    ]:
        try:
            build_microsocks_args(**kwargs)
        except ValueError as exc:
            validation_errors[label] = str(exc)

    binary = shutil.which("microsocks")
    if not binary:
        return {
            "ok": len(validation_errors) == 3,
            "skipped_binary": "microsocks binary not present in this container",
            "validation_errors": validation_errors,
        }

    # 1. Raw startup-failure detection: -1 without credentials exits rc=1.
    fail_1 = subprocess.run(
        [binary, "-1", "-i", "127.0.0.1", "-p", str(find_free_port())],
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    # 2. Raw startup-failure detection: -w without credentials exits rc=1.
    fail_w = subprocess.run(
        [binary, "-w", "127.0.0.1", "-i", "127.0.0.1", "-p", str(find_free_port())],
        capture_output=True,
        text=True,
        timeout=5.0,
    )

    dummy_user = "spike-user"
    dummy_pass = "spike-dummy-pass"

    def run_and_inspect(scrub: bool) -> dict[str, Any]:
        port = find_free_port()
        args = build_microsocks_args(
            user=dummy_user,
            password=dummy_pass,
            auth_once=False,
            whitelist="",
            listen_ip="127.0.0.1",
            port=port,
            scrub_argv=scrub,
        )
        proc = subprocess.Popen(
            [binary, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.3)
            if proc.poll() is not None:
                return {"running": False, "returncode": proc.returncode, "stderr": proc.stderr.read().strip()}
            cmdline = read_cmdline(proc.pid)
            tcp_ok = False
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                    tcp_ok = True
            except OSError:
                tcp_ok = False
            return {
                "running": True,
                "cmdline_repr": repr(cmdline),
                "contains_user": dummy_user in (cmdline or ""),
                "contains_pass": dummy_pass in (cmdline or ""),
                "contains_ip_or_port": ("127.0.0.1" in (cmdline or "")) or (str(port) in (cmdline or "")),
                "tcp_listen_ok": tcp_ok,
            }
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)

    with_zero = run_and_inspect(scrub=True)
    without_zero = run_and_inspect(scrub=False)

    ok = (
        len(validation_errors) == 3
        and fail_1.returncode != 0
        and fail_w.returncode != 0
        and with_zero["running"]
        and with_zero["tcp_listen_ok"]
        and not with_zero["contains_user"]
        and not with_zero["contains_pass"]
        and not with_zero["contains_ip_or_port"]
    )
    return {
        "ok": ok,
        "validation_errors": validation_errors,
        "fail_auth_once_without_creds": {
            "returncode": fail_1.returncode,
            "stderr": (fail_1.stderr or fail_1.stdout).strip(),
        },
        "fail_whitelist_without_creds": {
            "returncode": fail_w.returncode,
            "stderr": (fail_w.stderr or fail_w.stdout).strip(),
        },
        "with_dash_zero": with_zero,
        "without_dash_zero": without_zero,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Non-production ExpressVPN runtime spike prototype")
    parser.add_argument("--check", choices=["all", "supervision", "http", "metrics", "microsocks"], default="all")
    parser.add_argument("--_supervisor-driver", dest="supervisor_driver", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.supervisor_driver:
        return _supervisor_driver(Path(args.supervisor_driver))

    checks = {
        "supervision": check_supervision,
        "http": check_http,
        "metrics": check_metrics,
        "microsocks": check_microsocks,
    }
    selected = list(checks) if args.check == "all" else [args.check]
    report: dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "checks": {},
    }
    all_ok = True
    for name in selected:
        result = checks[name]()
        report["checks"][name] = result
        all_ok = all_ok and bool(result.get("ok"))

    report["overall_ok"] = all_ok
    print(json.dumps(report, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
