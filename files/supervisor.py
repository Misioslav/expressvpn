#!/usr/bin/env python3
"""ExpressVPN container entrypoint and runtime supervisor (Python 3 stdlib only).

Preserves the container entrypoint contract (/bin/bash /expressvpn/start.sh),
environment variable names/defaults, optional command override behavior, and the
/tmp/expressvpn/reconnect-failure.flag health signal.
"""

from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

# Keep these path literals aligned with the container layout (and sandbox
# staging in tests/runtime_characterization_test.sh).
FAILURE_FLAG_PATH = "/tmp/expressvpn/reconnect-failure.flag"
RUNTIME_STATE_DIR = os.path.dirname(FAILURE_FLAG_PATH)
RESOLV_CONF_PATH = "/etc/resolv.conf"
INIT_SCRIPT_CANDIDATES = (
    "/etc/init.d/expressvpn-service",
    "/etc/init.d/expressvpn",
)
SYS_NET_DIR = "/sys/class/net"
DEFAULT_CODE_FILE = "/run/secrets/expressvpn_code"
CODE_FILE_MAX_BYTES = 4096
EXPRESSVPN_DIR = "/expressvpn"
METRICS_HTTPD_LOG = "/tmp/metrics-httpd.log"
METRICS_SOCAT_LOG = "/tmp/metrics-socat.log"

ALLOWED_PROTOCOLS = frozenset(
    {
        "auto",
        "lightwayudp",
        "lightwaytcp",
        "openvpnudp",
        "openvpntcp",
        "wireguard",
    }
)

DEFAULT_CONNECT_TIMEOUT = 30.0
DEFAULT_CONNECTION_CHECK_INTERVAL = 30.0
DEFAULT_RECONNECT_FAILURE_THRESHOLD = 3
DEFAULT_SHUTDOWN_TIMEOUT = 5.0
DEFAULT_BACKOFF_SCHEDULE = (0.5, 1.0, 2.0, 4.0, 8.0, 15.0)
DEFAULT_SERVICE_FAILURE_THRESHOLD = 3
DEFAULT_STABLE_UPTIME_SECONDS = 30.0
DNS_CHAIN_NAME = "xvpn_dns_ip_exceptions"
INBOUND_CHAIN_NAME = "xvpn_inbound"
TUNNEL_IFACE_PATTERNS = ("tun+", "wg+")
# "tunl0" is the kernel's IP-in-IP fallback device, not a VPN tunnel.
TUNNEL_IFACE_RE = re.compile(r"^(?!tunl)(?:tun|wg)")
DEFAULT_TUNNEL_VALIDATION_ATTEMPTS = 2
TUNNEL_REMEDIATION_DELAY = 2.0
BACKGROUND_ENABLE_ATTEMPTS = 3
BACKGROUND_ENABLE_BACKOFF = (1.0, 2.0)


def log(message: str) -> None:
    print(f"[start] {message}", flush=True)


def _parse_float_env(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log(f"Invalid {name}={raw!r}; using default {default}.")
        return default
    return value if value >= minimum else default


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log(f"Invalid {name}={raw!r}; using default {default}.")
        return default


def _parse_backoff_schedule(default: tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE) -> tuple[float, ...]:
    base_raw = os.environ.get("SERVICE_RESTART_BACKOFF_BASE", "").strip()
    max_raw = os.environ.get("SERVICE_RESTART_MAX_BACKOFF", "").strip()
    if not base_raw and not max_raw:
        return default
    base = _parse_float_env("SERVICE_RESTART_BACKOFF_BASE", default[0], minimum=0.01)
    cap = _parse_float_env("SERVICE_RESTART_MAX_BACKOFF", default[-1], minimum=base)
    schedule: list[float] = []
    delay = base
    while delay < cap and len(schedule) < 10:
        schedule.append(round(delay, 4))
        delay *= 2.0
    schedule.append(round(cap, 4))
    return tuple(schedule)


def desired_state_path() -> Path:
    override = os.environ.get("DESIRED_STATE_FILE", "").strip()
    if override:
        return Path(override)
    return Path(RUNTIME_STATE_DIR) / "desired-state.json"


def control_lock_path(state_path: Path) -> Path:
    return state_path.with_name(f".{state_path.name}-control.lock")


def health_status_path() -> Path:
    return Path(RUNTIME_STATE_DIR) / "service-health.json"


def supervisor_pid_path() -> Path:
    return Path(RUNTIME_STATE_DIR) / "supervisor.pid"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _remove_file_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log(f"Unable to remove {path}: {exc}")


def write_desired_state(
    path: Path,
    *,
    desired_connected: bool | None = None,
    target: str | None = None,
    protocol: str | None = None,
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state: dict[str, Any] = {}
            if path.exists():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        state = loaded
                except Exception:
                    state = {}
            if desired_connected is not None:
                state["desired_connected"] = bool(desired_connected)
            if target is not None:
                state["target"] = target
            if protocol is not None:
                state["protocol"] = protocol
            state["updated_at"] = round(time.time(), 3)
            _atomic_write_json(path, state)
            return state
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def read_desired_state(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("desired state must be a JSON object")
    return data


def normalize_region(region: str) -> str:
    value = region.strip().lower().replace(" ", "-").replace("_", "-")
    value = re.sub(r"-+", "-", value).strip("-")
    return value or "smart"


def region_candidates(region: str) -> list[str]:
    normalized = normalize_region(region)
    candidates = [normalized]
    if normalized != "smart" and not re.search(r"-[0-9]+$", normalized):
        candidates.append(f"{normalized}-1")
    return candidates


def tunnel_interfaces(sys_net_dir: str | None = None) -> list[str]:
    """Return present tun*/wg* interfaces, with tun0 first."""
    base = SYS_NET_DIR if sys_net_dir is None else sys_net_dir
    try:
        names = os.listdir(base)
    except OSError:
        return []
    found = [
        name
        for name in names
        if TUNNEL_IFACE_RE.match(name) and os.path.isdir(os.path.join(base, name))
    ]
    return sorted(found, key=lambda name: (name != "tun0", name))


def _read_code_file(path: str, source: str) -> str:
    """Read an activation code file; log failures without paths or contents."""
    try:
        if not os.path.isfile(path):
            log(f"{source} is not a readable regular file.")
            return ""
        with open(path, "rb") as fh:
            raw = fh.read(CODE_FILE_MAX_BYTES + 1)
        if len(raw) > CODE_FILE_MAX_BYTES:
            log(f"{source} is too large to be an activation code.")
            return ""
        code = raw.decode("utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        log(f"Unable to read {source} ({type(exc).__name__}).")
        return ""
    if not code:
        log(f"{source} is empty.")
    return code


def _has_ipv4_dns_whitelist(dns_list: str) -> bool:
    for addr in re.split(r"[\s,]+", dns_list.strip()):
        if not addr:
            continue
        try:
            if ipaddress.ip_address(addr).version == 6:
                continue
        except ValueError:
            pass
        return True
    return False


def ensure_dns_whitelist_position(
    whitelist_dns: str | None = None,
    *,
    chain_name: str = DNS_CHAIN_NAME,
    log_fn: Callable[[str], None] = log,
) -> bool:
    """Ensure the IPv4 DNS whitelist chain jumps from OUTPUT rule 1."""
    dns_list = os.environ.get("WHITELIST_DNS", "") if whitelist_dns is None else whitelist_dns
    if not _has_ipv4_dns_whitelist(dns_list):
        return False
    if shutil.which("iptables") is None:
        return False
    try:
        if _run_cmd(["iptables", "-S", chain_name], timeout=5.0).returncode != 0:
            return False
        for _ in range(10):
            if _run_cmd(["iptables", "-C", "OUTPUT", "-j", chain_name], timeout=5.0).returncode != 0:
                break
            if _run_cmd(["iptables", "-D", "OUTPUT", "-j", chain_name], timeout=5.0).returncode != 0:
                if _run_cmd(["iptables", "-C", "OUTPUT", "-j", chain_name], timeout=5.0).returncode == 0:
                    log_fn(f"Failed to re-position DNS whitelist chain {chain_name} at OUTPUT 1.")
                    return False
                break
        else:
            if _run_cmd(["iptables", "-C", "OUTPUT", "-j", chain_name], timeout=5.0).returncode == 0:
                log_fn(f"Failed to remove duplicate OUTPUT jumps for DNS whitelist chain {chain_name}.")
                return False
        if _run_cmd(["iptables", "-I", "OUTPUT", "1", "-j", chain_name], timeout=5.0).returncode != 0:
            log_fn(f"Failed to re-position DNS whitelist chain {chain_name} at OUTPUT 1.")
            return False
        return True
    except (OSError, subprocess.SubprocessError):
        log_fn(f"Failed to re-position DNS whitelist chain {chain_name} at OUTPUT 1.")
        return False


def _run_cmd(
    argv: list[str],
    *,
    timeout: float | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=check,
    )


def _combined_output(proc: subprocess.CompletedProcess[str]) -> str:
    parts = [part for part in (proc.stdout, proc.stderr) if part]
    return "\n".join(parts).strip()


def _terminate_process(proc: subprocess.Popen[Any], timeout: float) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    deadline = time.monotonic() + max(0.1, timeout)
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _close_process_log(fh: Any) -> None:
    if fh is not None:
        try:
            fh.close()
        except OSError:
            pass


def _parse_bind_ip(
    name: str,
    raw: str | None,
    default: str = "0.0.0.0",
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    candidate = (raw or "").strip() or default
    if "%" in candidate:
        raise ValueError(
            f"{name} must be an IPv4 or IPv6 address without a zone identifier (received: {candidate})"
        )
    try:
        return ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise ValueError(
            f"{name} must be a valid IPv4 or IPv6 address (received: {candidate})"
        ) from exc


def _metrics_listen_specs(bind_addr: ipaddress.IPv4Address | ipaddress.IPv6Address, port: str) -> tuple[str, str]:
    bind_ip = str(bind_addr)
    if bind_addr.version == 6:
        httpd_listen = f"[{bind_ip}]:{port}"
        socat_listen = (
            f"TCP6-LISTEN:{port},reuseaddr,fork"
            if bind_addr.is_unspecified
            else f"TCP6-LISTEN:{port},reuseaddr,fork,bind=[{bind_ip}]"
        )
        return httpd_listen, socat_listen
    httpd_listen = f"{bind_ip}:{port}"
    socat_listen = (
        f"TCP-LISTEN:{port},reuseaddr,fork"
        if bind_addr.is_unspecified
        else f"TCP-LISTEN:{port},reuseaddr,fork,bind={bind_ip}"
    )
    return httpd_listen, socat_listen


def _tcp_probe_address(bind_ip: str) -> str:
    if bind_ip in ("", "0.0.0.0", "*"):
        return "127.0.0.1"
    if bind_ip in ("::", "::0"):
        return "::1"
    return bind_ip


def _tcp_listening(host: str, port: int, timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _validate_metrics_path(path: str, www_dir: Path, source: Path) -> Path:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        log(f"METRICS_PATH must not contain control characters (received: {path!r})")
        raise SystemExit(1)
    if not path.startswith("/"):
        log(f"METRICS_PATH must be absolute (received: {path})")
        raise SystemExit(1)
    if not path.endswith(".cgi"):
        log(f"METRICS_PATH must end with .cgi (received: {path})")
        raise SystemExit(1)
    if any(ch in path for ch in ("?", "#", "\\")):
        log(f"METRICS_PATH must not contain '?', '#', or '\\' (received: {path!r})")
        raise SystemExit(1)
    if any(part in ("", ".", "..") for part in path.split("/")[1:]):
        log(f"METRICS_PATH must not contain empty, '.', or '..' path segments (received: {path!r})")
        raise SystemExit(1)

    www_root = www_dir.resolve()
    source_resolved = source.resolve()
    dest = (www_dir / path.lstrip("/")).resolve()
    try:
        dest.relative_to(www_root)
    except ValueError:
        log(f"METRICS_PATH must stay within {www_dir} (received: {path!r})")
        raise SystemExit(1)
    if dest == www_root:
        log(f"METRICS_PATH must refer to a file within {www_dir} (received: {path!r})")
        raise SystemExit(1)
    if dest == source_resolved or (dest.exists() and source.exists() and os.path.samefile(source, dest)):
        log(f"METRICS_PATH must not overwrite {source} (received: {path!r})")
        raise SystemExit(1)
    return dest


@dataclass
class ManagedService:
    name: str
    launcher: Callable[[], tuple[subprocess.Popen[Any], Any]]
    backoff_schedule: tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE
    failure_threshold: int = DEFAULT_SERVICE_FAILURE_THRESHOLD
    stable_uptime: float = DEFAULT_STABLE_UPTIME_SECONDS
    enabled: bool = True
    proc: subprocess.Popen[Any] | None = None
    log_fh: Any = None
    started_at: float | None = None
    next_restart_at: float = 0.0
    restarts: int = 0
    consecutive_failures: int = 0
    last_exit_code: int | None = None
    last_error: str | None = None
    stopped: bool = False
    health_probe: Callable[[], bool] | None = None
    health_probe_interval: float = 5.0
    health_probe_ok: bool = True
    _next_health_probe_at: float = 0.0

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def is_healthy(self) -> bool:
        if not self.enabled:
            return True
        if self.consecutive_failures >= self.failure_threshold:
            return False
        if self.proc is not None and self.proc.poll() is not None:
            return False
        if self.health_probe is not None and not self.health_probe_ok:
            return False
        return self.proc is not None or self.last_error is None

    def start(self, *, is_restart: bool = False) -> bool:
        if not self.enabled or self.stopped:
            return False
        _close_process_log(self.log_fh)
        self.log_fh = None
        try:
            proc, log_fh = self.launcher()
        except Exception as exc:
            self.proc = None
            self.started_at = None
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.consecutive_failures += 1
            delay = self._next_backoff_delay()
            self.next_restart_at = time.monotonic() + delay
            action = "restart" if is_restart else "start"
            log(
                f"Service {self.name} failed to {action}: {self.last_error} "
                f"(failures={self.consecutive_failures}, retry in {delay}s)."
            )
            return False

        self.proc = proc
        self.log_fh = log_fh
        self.started_at = time.monotonic()
        self.next_restart_at = 0.0
        self.health_probe_ok = True
        self._next_health_probe_at = self.started_at + self.health_probe_interval
        if is_restart:
            self.restarts += 1
            log(f"Restarted service {self.name} (PID {proc.pid}, restart #{self.restarts}).")
        return True

    def _next_backoff_delay(self) -> float:
        idx = min(max(self.consecutive_failures - 1, 0), len(self.backoff_schedule) - 1)
        return self.backoff_schedule[idx]

    def check(self, now: float | None = None) -> None:
        if not self.enabled or self.stopped:
            return
        if now is None:
            now = time.monotonic()
        if self.proc is not None:
            rc = self.proc.poll()
            if rc is None:
                if self.started_at is not None and (now - self.started_at) >= self.stable_uptime:
                    self.consecutive_failures = 0
                    self.last_error = None
                if self.health_probe is not None and now >= self._next_health_probe_at:
                    self._next_health_probe_at = now + self.health_probe_interval
                    try:
                        probe_ok = bool(self.health_probe())
                    except Exception:
                        probe_ok = False
                    self.health_probe_ok = probe_ok
                    if probe_ok:
                        return
                    self.consecutive_failures += 1
                    self.last_error = "health probe failed"
                    _terminate_process(self.proc, timeout=1.0)
                    self.last_exit_code = self.proc.returncode
                    self.proc = None
                    self.started_at = None
                    _close_process_log(self.log_fh)
                    self.log_fh = None
                    delay = self._next_backoff_delay()
                    self.next_restart_at = now + delay
                    log(
                        f"Service {self.name} health probe failed "
                        f"(failures={self.consecutive_failures}); restarting in {delay}s."
                    )
                    if self.consecutive_failures >= self.failure_threshold:
                        log(
                            f"Service {self.name} exceeded failure threshold "
                            f"({self.failure_threshold}); marking unhealthy."
                        )
                    return
                return
            self.last_exit_code = rc
            self.last_error = f"exited with code {rc}"
            self.consecutive_failures += 1
            _close_process_log(self.log_fh)
            self.log_fh = None
            self.proc = None
            self.started_at = None
            delay = self._next_backoff_delay()
            self.next_restart_at = now + delay
            log(
                f"Service {self.name} exited unexpectedly (code {rc}, "
                f"failures={self.consecutive_failures}); restarting in {delay}s."
            )
            if self.consecutive_failures >= self.failure_threshold:
                log(
                    f"Service {self.name} exceeded failure threshold "
                    f"({self.failure_threshold}); marking unhealthy."
                )
            return

        if now >= self.next_restart_at:
            self.start(is_restart=True)

    def stop(self, timeout: float) -> None:
        self.stopped = True
        if self.proc is not None:
            _terminate_process(self.proc, timeout=timeout)
            self.last_exit_code = self.proc.returncode
            self.proc = None
        _close_process_log(self.log_fh)
        self.log_fh = None
        self.started_at = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "running": self.is_running(),
            "healthy": self.is_healthy(),
            "restarts": self.restarts,
            "consecutive_failures": self.consecutive_failures,
            "last_exit_code": self.last_exit_code,
            "last_error": self.last_error,
        }


@dataclass
class DaemonStatus:
    enabled: bool = True
    running: bool = True
    restarts: int = 0
    consecutive_failures: int = 0
    next_restart_at: float = 0.0
    last_error: str | None = None
    failure_threshold: int = DEFAULT_SERVICE_FAILURE_THRESHOLD

    def is_healthy(self) -> bool:
        if not self.enabled:
            return True
        return self.running or self.consecutive_failures < self.failure_threshold

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "running": self.running,
            "healthy": self.is_healthy(),
            "restarts": self.restarts,
            "consecutive_failures": self.consecutive_failures,
            "last_exit_code": None,
            "last_error": self.last_error,
        }


@dataclass
class ExpressVPNRuntime:
    stop_event: threading.Event = field(default_factory=threading.Event)
    services: list[ManagedService] = field(default_factory=list)
    daemon_status: DaemonStatus = field(default_factory=DaemonStatus)
    desired_connected: bool = True
    target: str = "smart"
    protocol: str = "lightwayudp"
    last_connected: bool = False
    vpn_failure_count: int = 0
    shutdown_signal: int | None = None
    _state_error_logged: bool = False
    _control_op_deferred: bool = False
    _last_health_state: dict[str, Any] | None = None
    _cleaned_up: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _backoff_schedule: tuple[float, ...] = field(default_factory=_parse_backoff_schedule)
    _service_failure_threshold: int = field(
        default_factory=lambda: _parse_int_env(
            "SERVICE_FAILURE_THRESHOLD", DEFAULT_SERVICE_FAILURE_THRESHOLD
        )
    )
    _stable_uptime: float = field(
        default_factory=lambda: _parse_float_env(
            "SERVICE_STABLE_UPTIME", DEFAULT_STABLE_UPTIME_SECONDS, minimum=0.1
        )
    )
    _shutdown_timeout: float = field(
        default_factory=lambda: _parse_float_env(
            "SHUTDOWN_TIMEOUT", DEFAULT_SHUTDOWN_TIMEOUT, minimum=0.2
        )
    )
    _init_service_name: str | None = None
    _activation_code: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.target = os.environ.get("SERVER", "smart") or "smart"
        self.protocol = (os.environ.get("PROTOCOL", "lightwayudp") or "auto").lower()
        self.daemon_status.failure_threshold = max(1, self._service_failure_threshold)
        self._failure_flag = Path(FAILURE_FLAG_PATH)
        self._desired_state_file = desired_state_path()
        self._health_file = health_status_path()
        self._pid_file = supervisor_pid_path()

    def has_ctl(self) -> bool:
        return shutil.which("expressvpnctl") is not None

    def restore_resolver(self) -> None:
        resolv = Path(RESOLV_CONF_PATH)
        if not resolv.is_file():
            return
        bak = Path(f"{RESOLV_CONF_PATH}.bak")
        shutil.copy2(resolv, bak)
        try:
            _run_cmd(["umount", RESOLV_CONF_PATH])
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.copy2(bak, resolv)
        _remove_file_if_exists(bak)

    def _detect_service_name(self) -> str | None:
        if self._init_service_name:
            return self._init_service_name
        for candidate in INIT_SCRIPT_CANDIDATES:
            if os.path.isfile(candidate):
                self._init_service_name = os.path.basename(candidate)
                return self._init_service_name
        return None

    def restart_service(self) -> None:
        service_name = self._detect_service_name()
        if not service_name:
            log("Unable to locate expressvpn init script")
            raise SystemExit(1)

        try:
            _run_cmd(["service", service_name, "stop"])
        except (OSError, subprocess.SubprocessError):
            pass

        try:
            proc = _run_cmd(["service", service_name, "start"])
        except (OSError, subprocess.SubprocessError) as exc:
            log(str(exc))
            log(f"Service {service_name} start failed!")
            raise SystemExit(1) from exc

        output = _combined_output(proc)
        if output:
            log(output)
        if proc.returncode != 0:
            log(f"Service {service_name} start failed!")
            raise SystemExit(1)
        self.daemon_status.running = True
        self.daemon_status.consecutive_failures = 0
        self.daemon_status.last_error = None

    def _attempt_daemon_restart(self, now: float) -> None:
        service_name = self._detect_service_name()
        if not service_name:
            self.daemon_status.running = False
            self.daemon_status.consecutive_failures += 1
            self.daemon_status.last_error = "unable to locate expressvpn init script"
            delay_idx = min(
                max(self.daemon_status.consecutive_failures - 1, 0),
                len(self._backoff_schedule) - 1,
            )
            delay = self._backoff_schedule[delay_idx]
            self.daemon_status.next_restart_at = now + delay
            log(f"VPN daemon init script missing (failures={self.daemon_status.consecutive_failures}).")
            return

        if now < self.daemon_status.next_restart_at:
            return

        try:
            proc = _run_cmd(["service", service_name, "start"], timeout=15.0)
        except (OSError, subprocess.SubprocessError) as exc:
            self.daemon_status.running = False
            self.daemon_status.consecutive_failures += 1
            self.daemon_status.last_error = f"{type(exc).__name__}: {exc}"
            delay_idx = min(
                max(self.daemon_status.consecutive_failures - 1, 0),
                len(self._backoff_schedule) - 1,
            )
            delay = self._backoff_schedule[delay_idx]
            self.daemon_status.next_restart_at = now + delay
            log(
                f"VPN daemon restart failed: {self.daemon_status.last_error} "
                f"(failures={self.daemon_status.consecutive_failures}, retry in {delay}s)."
            )
            return

        if proc.returncode == 0:
            self.daemon_status.restarts += 1
            self.daemon_status.running = self.check_daemon()
            if self.daemon_status.running:
                self.daemon_status.consecutive_failures = 0
                self.daemon_status.last_error = None
                self.daemon_status.next_restart_at = 0.0
                log(f"Restarted VPN daemon service {service_name} (restart #{self.daemon_status.restarts}).")
                return

        output = _combined_output(proc)
        self.daemon_status.running = False
        self.daemon_status.consecutive_failures += 1
        self.daemon_status.last_error = output or f"service start exited {proc.returncode}"
        delay_idx = min(
            max(self.daemon_status.consecutive_failures - 1, 0),
            len(self._backoff_schedule) - 1,
        )
        delay = self._backoff_schedule[delay_idx]
        self.daemon_status.next_restart_at = now + delay
        log(
            f"VPN daemon service {service_name} failed to recover "
            f"(failures={self.daemon_status.consecutive_failures}, retry in {delay}s)."
        )

    def check_daemon(self) -> bool:
        try:
            proc = _run_cmd(["expressvpnctl", "status"], timeout=5.0)
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def check_connected(self) -> bool:
        try:
            proc = _run_cmd(["expressvpnctl", "get", "connectionstate"], timeout=5.0)
            return proc.returncode == 0 and proc.stdout.strip() == "Connected"
        except (OSError, subprocess.SubprocessError):
            return False

    def disconnect_vpn(self) -> int:
        try:
            proc = _run_cmd(["expressvpnctl", "disconnect"], timeout=10.0)
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"Unable to disconnect VPN: {exc}")
            return 1
        if proc.returncode != 0:
            output = _combined_output(proc)
            if output:
                log(output)
            return proc.returncode
        return 0

    @contextlib.contextmanager
    def _try_control_lock(self) -> Iterator[bool]:
        """Try to acquire the shared control-API operation lock without blocking."""
        lock_path = control_lock_path(self._desired_state_file)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _enforce_disconnected_locked(self) -> None:
        self.sync_desired_state()
        if self.desired_connected:
            return
        tun_present = bool(tunnel_interfaces())
        connected = self.check_connected()
        if connected or tun_present:
            log("Desired VPN state is disconnected while tunnel is active; disconnecting.")
            rc = self.disconnect_vpn()
            connected = self.check_connected()
            if rc != 0:
                log(f"Disconnect enforcement failed (rc={rc}); will retry.")
        self.last_connected = connected
        if not connected:
            self.vpn_failure_count = 0
            self.clear_failure_flag()

    def _enforce_disconnected(self) -> None:
        with self._try_control_lock() as acquired:
            if not acquired:
                if not self._control_op_deferred:
                    log("Control API operation in progress; deferring disconnect enforcement.")
                self._control_op_deferred = True
                return
            self._control_op_deferred = False
            self._enforce_disconnected_locked()

    def wait_for_condition(
        self,
        check_fn: Callable[[], bool],
        timeout: float,
        interval: float,
    ) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.stop_event.is_set():
                return False
            if check_fn():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.stop_event.wait(min(interval, remaining))

    def wait_for_daemon(self) -> bool:
        return self.wait_for_condition(self.check_daemon, timeout=120.0, interval=2.0)

    def enable_background(self) -> bool:
        for attempt in range(1, BACKGROUND_ENABLE_ATTEMPTS + 1):
            try:
                proc = _run_cmd(["expressvpnctl", "background", "enable"], timeout=10.0)
                if proc.returncode == 0:
                    return True
                reason = f"exit code {proc.returncode}"
            except (OSError, subprocess.SubprocessError) as exc:
                reason = type(exc).__name__
            log(
                "Unable to enable expressvpnctl background mode "
                f"(attempt {attempt}/{BACKGROUND_ENABLE_ATTEMPTS}, {reason})."
            )
            if attempt < BACKGROUND_ENABLE_ATTEMPTS:
                delay = BACKGROUND_ENABLE_BACKOFF[min(attempt, len(BACKGROUND_ENABLE_BACKOFF)) - 1]
                if self.stop_event.wait(delay):
                    return False
        log("Giving up on expressvpnctl background mode; continuing startup.")
        return False

    def load_activation_code(self) -> None:
        """Resolve the activation code once and remove it from the environment.

        Order: CODE_FILE, then the default secret file, then CODE. Every child
        process started afterwards inherits an environment without either
        variable.
        """
        if self._activation_code is not None:
            return
        env_code = os.environ.pop("CODE", "")
        code_file = os.environ.pop("CODE_FILE", "").strip()
        code = ""
        if code_file:
            code = _read_code_file(code_file, "CODE_FILE")
            if code:
                log("Using activation code from CODE_FILE.")
        if not code and os.path.exists(DEFAULT_CODE_FILE):
            code = _read_code_file(DEFAULT_CODE_FILE, DEFAULT_CODE_FILE)
            if code:
                log(f"Using activation code from {DEFAULT_CODE_FILE}.")
        if not code and env_code:
            code = env_code
            if code_file:
                log("Falling back to the CODE environment variable.")
        self._activation_code = code

    def activate_account(self) -> None:
        self.load_activation_code()
        code = self._activation_code or ""
        if not code:
            log("Activation code is required (CODE_FILE or CODE).")
            raise SystemExit(1)
        if not self.wait_for_daemon():
            log("ExpressVPN daemon not responding; activation aborted.")
            raise SystemExit(1)

        fd, code_file = tempfile.mkstemp(prefix="expressvpn-code-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(code)
            try:
                proc = _run_cmd(["expressvpnctl", "--timeout", "60", "login", code_file], timeout=70.0)
            except (OSError, subprocess.SubprocessError) as exc:
                log(f"Activation command failed! ({type(exc).__name__})")
                raise SystemExit(1) from exc
        finally:
            _remove_file_if_exists(Path(code_file))

        output = _combined_output(proc).replace(code, "[redacted]")
        if proc.returncode != 0:
            if "already logged into account" in output.lower():
                if output:
                    log(output)
                log("Already logged in; skipping activation.")
                self.enable_background()
                return
            if output:
                log(output)
            log("Activation command failed!")
            raise SystemExit(1)
        self.enable_background()

    def set_protocol(self, value: str) -> str:
        proto = (value or "auto").lower()
        if proto not in ALLOWED_PROTOCOLS:
            log(f"Unsupported PROTOCOL value: {proto}")
            raise SystemExit(1)
        try:
            proc = _run_cmd(["expressvpnctl", "set", "protocol", proto], timeout=10.0)
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"Unable to set protocol to {proto}")
            raise SystemExit(1) from exc
        if proc.returncode != 0:
            log(f"Unable to set protocol to {proto}")
            raise SystemExit(1)
        self.protocol = proto
        return proto

    def wait_for_smart_location(self) -> None:
        try:
            initial = _run_cmd(["expressvpnctl", "get", "smart"], timeout=5.0).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return
        if not initial:
            return
        for _ in range(15):
            if self.stop_event.wait(2.0):
                return
            try:
                current = _run_cmd(["expressvpnctl", "get", "smart"], timeout=5.0).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                continue
            if current and current != initial:
                log(f"Smart location updated from {initial} to {current}")
                return
        log(f"Smart location stayed at {initial}; connecting anyway")

    def connect_region(self, region: str) -> tuple[int, str]:
        last_output = ""
        region_lookup_failed = True
        for candidate in region_candidates(region):
            try:
                proc = _run_cmd(["expressvpnctl", "connect", candidate], timeout=30.0)
            except (OSError, subprocess.SubprocessError) as exc:
                last_output = str(exc)
                region_lookup_failed = False
                continue
            if proc.returncode == 0:
                if candidate != region:
                    log(f"Resolved SERVER {region} to {candidate}")
                return 0, candidate
            output = _combined_output(proc)
            last_output = output
            if "cannot find region" not in output.lower():
                region_lookup_failed = False
        if last_output:
            log(last_output)
        return (2 if region_lookup_failed else 1), region

    def connect_region_with_retries(self, region: str) -> str:
        attempts = 3
        delay = 2.0
        for attempt in range(1, attempts + 1):
            log(f"Connect attempt {attempt}/{attempts} to {region}...")
            rc, resolved = self.connect_region(region)
            if rc == 0:
                return resolved
            if rc != 2:
                log(f"Unable to connect to {region}.")
                raise SystemExit(1)
            if attempt < attempts:
                log(
                    f"Region {region} was not found; retrying in {int(delay)}s "
                    "in case the region list is still loading."
                )
                if self.stop_event.wait(delay):
                    raise SystemExit(0 if self.shutdown_signal is not None else 1)
        log(f"Unable to resolve region {region} after {attempts} attempts.")
        raise SystemExit(1)

    def ensure_dns_whitelist_position(self) -> None:
        ensure_dns_whitelist_position()

    def wait_for_connection(self, timeout: float | None = None, interval: float | None = None) -> bool:
        if timeout is None:
            timeout = _parse_float_env("CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT, minimum=0.05)
        if interval is None:
            interval = _parse_float_env(
                "CONNECT_POLL_INTERVAL",
                min(2.0, max(0.05, timeout / 5.0)),
                minimum=0.02,
            )
        if self.stop_event.is_set() or self.shutdown_signal is not None:
            return False
        connected = self.wait_for_condition(self.check_tunnel, timeout=timeout, interval=interval)
        if connected:
            self.last_connected = True
            self.ensure_dns_whitelist_position()
        else:
            self.last_connected = False
            log(
                f"Timed out waiting for VPN connection after {timeout:.2f}s "
                "(requires Connected state and a tun*/wg* interface)."
            )
        return connected

    def check_tunnel(self) -> bool:
        return self.check_connected() and bool(tunnel_interfaces())

    def validate_tunnel(
        self,
        target: str,
        *,
        still_wanted: Callable[[], bool] = lambda: True,
    ) -> bool:
        """Validate a new connection, reconnecting a bounded number of times.

        Returns False when validation keeps failing, shutdown starts, or
        ``still_wanted`` reports that the connection is no longer desired.
        """
        attempts = min(
            10,
            max(1, _parse_int_env("TUNNEL_VALIDATION_ATTEMPTS", DEFAULT_TUNNEL_VALIDATION_ATTEMPTS)),
        )
        connect_rc = 0
        for attempt in range(1, attempts + 1):
            if connect_rc == 0 and self.wait_for_connection():
                return True
            if self.stop_event.is_set() or self.shutdown_signal is not None or not still_wanted():
                return False
            if attempt == attempts:
                break
            log(
                f"Tunnel validation failed (attempt {attempt}/{attempts}); "
                "disconnecting and retrying."
            )
            self.disconnect_vpn()
            if self.stop_event.wait(TUNNEL_REMEDIATION_DELAY) or not still_wanted():
                return False
            connect_rc, _ = self.connect_region(target)
        log(f"Tunnel validation failed after {attempts} attempt(s).")
        return False

    def apply_network_lock(self, *, strict: bool = True) -> bool:
        proc = _run_cmd(["bash", f"{EXPRESSVPN_DIR}/uname.sh"], timeout=10.0)
        output = _combined_output(proc)
        if output:
            print(output, flush=True)
        if proc.returncode != 0:
            log(f"Network Lock script exited with code {proc.returncode}.")
            if strict:
                raise SystemExit(1)
            return False
        return True

    def apply_lan_routes(self) -> None:
        if os.environ.get("ALLOW_LAN", "true") != "true":
            return
        lan_cidr = os.environ.get("LAN_CIDR", "")
        if not lan_cidr:
            return
        try:
            proc = _run_cmd(["ip", "route", "show", "default"], timeout=5.0)
        except (OSError, subprocess.SubprocessError):
            log("Unable to determine default gateway for LAN routes.")
            return
        first_line = proc.stdout.splitlines()[0] if proc.stdout.splitlines() else ""
        parts = first_line.split()
        gateway = parts[2] if len(parts) > 2 else ""
        default_iface = parts[4] if len(parts) > 4 else ""
        if not gateway:
            log("Unable to determine default gateway for LAN routes.")
            return
        if not default_iface:
            log("Unable to determine default network interface for LAN routes.")
            return
        for cidr in re.split(r"[\s,]+", lan_cidr.strip()):
            if not cidr:
                continue
            try:
                route_proc = _run_cmd(
                    ["ip", "route", "replace", cidr, "via", gateway, "dev", default_iface],
                    timeout=5.0,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                log(f"Failed to add LAN route for {cidr}: {exc}")
                continue
            if route_proc.returncode == 0:
                log(f"Added LAN route for {cidr} via {gateway} on {default_iface}")
            else:
                log(f"Failed to add LAN route for {cidr} via {gateway} on {default_iface}")

    def apply_dns_whitelist(self) -> None:
        dns_list = os.environ.get("WHITELIST_DNS", "")
        if not dns_list:
            return
        if shutil.which("iptables") is None:
            log("iptables not available; skipping DNS whitelist.")
            return

        try:
            chain_ready = False
            for _ in range(10):
                if _run_cmd(["iptables", "-S", DNS_CHAIN_NAME], timeout=5.0).returncode == 0:
                    chain_ready = True
                    break
                if self.stop_event.wait(1.0):
                    return

            if not chain_ready:
                if _run_cmd(["iptables", "-N", DNS_CHAIN_NAME], timeout=5.0).returncode == 0:
                    log(f"Created DNS whitelist chain {DNS_CHAIN_NAME} (network lock not ready yet).")
                if _run_cmd(["iptables", "-S", DNS_CHAIN_NAME], timeout=5.0).returncode == 0:
                    chain_ready = True

            if not chain_ready:
                log(f"DNS whitelist chain {DNS_CHAIN_NAME} not available; skipping DNS whitelist.")
                return

            if _has_ipv4_dns_whitelist(dns_list):
                self.ensure_dns_whitelist_position()

            for addr in re.split(r"[\s,]+", dns_list.strip()):
                if not addr:
                    continue
                try:
                    parsed_addr = ipaddress.ip_address(addr)
                except ValueError:
                    parsed_addr = None
                if parsed_addr is not None and parsed_addr.version == 6:
                    log(
                        f"Skipping IPv6 DNS whitelist address {addr}: "
                        "DNS whitelist manages IPv4 iptables rules only."
                    )
                    continue
                for proto in ("udp", "tcp"):
                    rule = [
                        DNS_CHAIN_NAME,
                        "-d",
                        f"{addr}/32",
                        "-p",
                        proto,
                        "-m",
                        proto,
                        "--dport",
                        "53",
                        "-j",
                        "ACCEPT",
                    ]
                    exists = _run_cmd(["iptables", "-C", *rule], timeout=5.0)
                    if exists.returncode == 0:
                        continue
                    appended = _run_cmd(["iptables", "-A", *rule], timeout=5.0)
                    if appended.returncode == 0:
                        log(f"Allowing DNS server traffic in iptables ({proto}): {addr}")
                    else:
                        log(f"Failed to add DNS whitelist rule ({proto}) for {addr}")
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"Unable to apply DNS whitelist rules: {exc}")

    def apply_network_rules_after_connect(self, *, strict_lock: bool = False) -> None:
        """Apply configured Network Lock mode, LAN routes and DNS whitelist rules.

        Called after every confirmed connection (initial startup and reconnect).
        Always delegates to ``uname.sh`` so ``NETWORK=on``/``off`` and any
        pass-through modes reach ``expressvpnctl set networklock`` while keeping
        initial handshake suppression in ``configure_preferences()``. LAN routes
        and DNS rules are idempotent so reapplication after reconnect does not
        duplicate rules.
        """
        if not self.apply_network_lock(strict=strict_lock):
            log("Unable to apply Network Lock after connect.")
        self.apply_lan_routes()
        self.apply_dns_whitelist()

    def allow_inbound_port(self, port: str) -> None:
        """Accept inbound TCP on ``port``, but not through tunnel interfaces.

        iptables allows one ``-i`` match per rule, so a dedicated chain returns
        early for tun*/wg* traffic before its ACCEPT rules are reached.
        """
        if shutil.which("iptables") is None:
            return

        def iptables(*args: str) -> bool:
            return _run_cmd(["iptables", *args], timeout=5.0).returncode == 0

        try:
            chain = INBOUND_CHAIN_NAME
            ready = iptables("-S", chain) or iptables("-N", chain)
            for pattern in TUNNEL_IFACE_PATTERNS:
                rule = ("-i", pattern, "-j", "RETURN")
                # Insert at the top so RETURN rules always precede ACCEPT rules.
                ready = ready and (iptables("-C", chain, *rule) or iptables("-I", chain, "1", *rule))
            accept = ("-p", "tcp", "--dport", str(port), "-j", "ACCEPT")
            ready = ready and (iptables("-C", chain, *accept) or iptables("-A", chain, *accept))
            ready = ready and (
                iptables("-C", "INPUT", "-j", chain) or iptables("-I", "INPUT", "1", "-j", chain)
            )
            if not ready:
                log(f"Unable to configure inbound iptables rule for port {port}.")
        except (OSError, subprocess.SubprocessError):
            log(f"Unable to configure inbound iptables rule for port {port}.")

    def configure_preferences(self) -> None:
        proto = self.set_protocol(os.environ.get("PROTOCOL", "lightwayudp"))
        # Network Lock blocks the initial handshake, so keep it off until connected.
        if _run_cmd(["expressvpnctl", "set", "networklock", "false"], timeout=10.0).returncode != 0:
            log("Unable to disable network lock before connecting.")
        allow_lan = os.environ.get("ALLOW_LAN", "true")
        if _run_cmd(["expressvpnctl", "set", "allowlan", allow_lan], timeout=10.0).returncode != 0:
            log(f"Unable to set allowlan to {allow_lan}")
        if _run_cmd(["expressvpnctl", "set", "autoconnect", "false"], timeout=10.0).returncode != 0:
            log("Unable to set autoconnect to false")

        try:
            _run_cmd(["expressvpnctl", "disconnect"], timeout=10.0)
        except (OSError, subprocess.SubprocessError):
            pass

        server = os.environ.get("SERVER", "smart") or "smart"
        if server == "smart":
            self.wait_for_smart_location()

        resolved = self.connect_region_with_retries(server)
        # Strict initial connection: never enable Network Lock or continue healthy on timeout.
        if not self.validate_tunnel(resolved):
            if self.shutdown_signal is not None:
                return
            log("Initial VPN connection failed; suppressing Network Lock and aborting startup.")
            self.mark_failure_flag()
            self.write_health_status(force_unhealthy=True)
            raise SystemExit(1)

        if _run_cmd(["expressvpnctl", "set", "autoconnect", "true"], timeout=10.0).returncode != 0:
            log("Unable to set autoconnect to true")
        self.apply_network_rules_after_connect(strict_lock=True)

        self.desired_connected = True
        self.target = resolved
        self.protocol = proto
        try:
            write_desired_state(
                self._desired_state_file,
                desired_connected=True,
                target=resolved,
                protocol=proto,
            )
        except OSError as exc:
            log(f"Unable to initialize desired state file {self._desired_state_file}: {exc}")

    def _spawn_logged(
        self,
        argv: list[str],
        *,
        log_path: str | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[subprocess.Popen[Any], Any]:
        log_fh = None
        stdout_target: Any = None
        stderr_target: Any = None
        if log_path is not None:
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_path, "ab")
            stdout_target = log_fh
            stderr_target = log_fh
        try:
            proc = subprocess.Popen(
                argv,
                stdout=stdout_target,
                stderr=stderr_target,
                env=env,
                start_new_session=True,
            )
        except Exception:
            _close_process_log(log_fh)
            raise
        return proc, log_fh

    def start_metrics_exporter(self) -> None:
        if os.environ.get("METRICS_PROMETHEUS", "off") != "on":
            return
        port = os.environ.get("METRICS_PORT", "9797")
        path = os.environ.get("METRICS_PATH", "/metrics.cgi")
        try:
            metrics_addr = _parse_bind_ip("METRICS_IP", os.environ.get("METRICS_IP"))
        except ValueError as exc:
            log(str(exc))
            raise SystemExit(1)
        httpd_listen, socat_listen = _metrics_listen_specs(metrics_addr, port)

        www_dir = Path(f"{EXPRESSVPN_DIR}/www")
        source = Path(f"{EXPRESSVPN_DIR}/metrics.cgi")
        dest = _validate_metrics_path(path, www_dir, source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        os.chmod(dest, 0o755)
        (www_dir / "httpd.conf").write_text("*.cgi:/bin/bash\n", encoding="utf-8")

        log(f"Starting metrics exporter on {httpd_listen} path {path}")
        _remove_file_if_exists(Path(METRICS_HTTPD_LOG))

        use_fallback = False

        def launch_metrics() -> tuple[subprocess.Popen[Any], Any]:
            nonlocal use_fallback
            if not use_fallback:
                proc, fh = self._spawn_logged(
                    [
                        "busybox",
                        "httpd",
                        "-f",
                        "-p",
                        httpd_listen,
                        "-h",
                        str(www_dir),
                        "-c",
                        str(www_dir / "httpd.conf"),
                    ],
                    log_path=METRICS_HTTPD_LOG,
                )
                return proc, fh
            exec_cmd = f"env METRICS_EXPECTED_PATH={shlex.quote(path)} {EXPRESSVPN_DIR}/metrics-server.sh"
            log(f"Starting metrics fallback server on {httpd_listen} via socat")
            return self._spawn_logged(
                [
                    "socat",
                    "-T30",
                    socat_listen,
                    f"EXEC:{exec_cmd},pipes",
                ],
                log_path=METRICS_SOCAT_LOG,
            )

        service = ManagedService(
            name="metrics",
            launcher=launch_metrics,
            backoff_schedule=self._backoff_schedule,
            failure_threshold=max(1, self._service_failure_threshold),
            stable_uptime=self._stable_uptime,
        )
        def _wait_early_exit(timeout_s: float = 1.0) -> None:
            deadline = time.monotonic() + timeout_s
            while service.is_running() and time.monotonic() < deadline:
                if self.stop_event.wait(0.05):
                    return

        if service.start():
            _wait_early_exit(1.0)
            if not service.is_running():
                err_text = ""
                try:
                    err_text = Path(METRICS_HTTPD_LOG).read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    pass
                log(f"Metrics exporter failed to start (see {METRICS_HTTPD_LOG}): {err_text}")
                try:
                    unpriv = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start").read_text().strip()
                except OSError:
                    unpriv = "1024"
                log(
                    f"Hint: ensure METRICS_PORT is >= {unpriv}, run with CAP_NET_BIND_SERVICE, "
                    "or start the container with '--security-opt seccomp=unconfined'."
                )
                use_fallback = True
                service.start(is_restart=True)
                _wait_early_exit(1.0)
                if not service.is_running():
                    log(
                        f"Unable to launch metrics fallback server, see {METRICS_SOCAT_LOG} for details"
                    )
        self.services.append(service)
        self.allow_inbound_port(port)

    def start_socks_proxy(self) -> None:
        if os.environ.get("SOCKS", "off") != "on":
            return
        # Normalise legacy "NONE" sentinel values used in older configs.
        socks_user = os.environ.get("SOCKS_USER", "")
        socks_pass = os.environ.get("SOCKS_PASS", "")
        if socks_user.lower() == "none":
            socks_user = ""
        if socks_pass.lower() == "none":
            socks_pass = ""
        if bool(socks_user) != bool(socks_pass):
            log("Error: Both SOCKS_USER and SOCKS_PASS must be set, or neither.")
            raise SystemExit(1)

        auth_once = os.environ.get("SOCKS_AUTH_ONCE", "false") == "true"
        whitelist = os.environ.get("SOCKS_WHITELIST", "")
        has_credentials = bool(socks_user and socks_pass)
        if auth_once and not has_credentials:
            log("Error: SOCKS_AUTH_ONCE requires both SOCKS_USER and SOCKS_PASS.")
            raise SystemExit(1)
        if whitelist and not has_credentials:
            log("Error: SOCKS_WHITELIST requires both SOCKS_USER and SOCKS_PASS.")
            raise SystemExit(1)

        args: list[str] = ["microsocks"]
        if os.environ.get("SOCKS_LOGS", "true") == "false":
            args.append("-q")
        if auth_once:
            args.append("-1")
        if whitelist:
            args.extend(["-w", whitelist])
        if socks_user:
            args.append("-0")
            args.extend(["-u", socks_user, "-P", socks_pass])
        socks_ip = os.environ.get("SOCKS_IP", "0.0.0.0") or "0.0.0.0"
        socks_port = os.environ.get("SOCKS_PORT", "1080") or "1080"
        try:
            port_num = int(socks_port)
            if not 1 <= port_num <= 65535:
                raise ValueError
        except ValueError:
            log(f"Error: Invalid SOCKS_PORT value: {socks_port}")
            raise SystemExit(1)
        args.extend(["-i", socks_ip, "-p", str(port_num)])

        log(f"Starting microsocks on {socks_ip}:{socks_port}")
        probe_host = _tcp_probe_address(socks_ip)
        health_interval = _parse_float_env("SOCKS_HEALTH_CHECK_INTERVAL", 5.0, minimum=0.1)
        service = ManagedService(
            name="socks",
            launcher=lambda: self._spawn_logged(args),
            backoff_schedule=self._backoff_schedule,
            failure_threshold=max(1, self._service_failure_threshold),
            stable_uptime=self._stable_uptime,
            health_probe=lambda: _tcp_listening(probe_host, port_num),
            health_probe_interval=health_interval,
        )
        started = service.start()
        self.services.append(service)
        if not started:
            return

        timeout = _parse_float_env("SOCKS_START_TIMEOUT", 3.0, minimum=0.05)
        deadline = time.monotonic() + timeout
        listening = False
        while time.monotonic() < deadline and not self.stop_event.is_set():
            if _tcp_listening(probe_host, port_num):
                listening = True
                break
            if not service.is_running():
                break
            time.sleep(0.05)
        if listening:
            log(f"SOCKS proxy is listening on {socks_ip}:{socks_port}")
        elif service.is_running() and not self.stop_event.is_set():
            log(
                f"SOCKS proxy failed to listen on {socks_ip}:{socks_port}; "
                "terminating for supervised restart."
            )
            if service.proc is not None:
                _terminate_process(service.proc, timeout=1.0)

    def start_control_server(self) -> None:
        if os.environ.get("CONTROL_SERVER", "off") != "on":
            return
        ctrl_ip = os.environ.get("CONTROL_IP", "0.0.0.0") or "0.0.0.0"
        ctrl_port = os.environ.get("CONTROL_PORT", "8000") or "8000"
        try:
            port_num = int(ctrl_port)
            if not 1 <= port_num <= 65535:
                raise ValueError
        except ValueError:
            log(f"Error: Invalid CONTROL_PORT value: {ctrl_port}")
            raise SystemExit(1)
        ctrl_script = f"{EXPRESSVPN_DIR}/control-server.sh"
        log(f"Starting ExpressVPN control server on {ctrl_ip}:{port_num}")
        try:
            os.chmod(ctrl_script, 0o755)
        except OSError:
            pass
        child_env = os.environ.copy()
        child_env["DESIRED_STATE_FILE"] = str(self._desired_state_file)
        probe_host = _tcp_probe_address(ctrl_ip)
        health_interval = _parse_float_env("CONTROL_HEALTH_CHECK_INTERVAL", 5.0, minimum=0.1)
        service = ManagedService(
            name="control_server",
            launcher=lambda: self._spawn_logged([ctrl_script], env=child_env),
            backoff_schedule=self._backoff_schedule,
            failure_threshold=max(1, self._service_failure_threshold),
            stable_uptime=self._stable_uptime,
            health_probe=lambda: _tcp_listening(probe_host, port_num),
            health_probe_interval=health_interval,
        )
        service.start()
        self.services.append(service)
        self.allow_inbound_port(str(port_num))

    def clear_failure_flag(self) -> None:
        if self._failure_flag.exists():
            _remove_file_if_exists(self._failure_flag)
            log(f"Cleared persistent failure flag at {self._failure_flag}.")

    def mark_failure_flag(self) -> None:
        self._failure_flag.parent.mkdir(parents=True, exist_ok=True)
        if not self._failure_flag.exists():
            self._failure_flag.touch()
            log(f"Marked failure flag at {self._failure_flag}; healthcheck will report unhealthy.")

    def sync_desired_state(self) -> None:
        try:
            data = read_desired_state(self._desired_state_file)
        except Exception as exc:
            if not self._state_error_logged:
                log(f"Unable to read desired state from {self._desired_state_file}: {exc}")
                self._state_error_logged = True
            return
        self._state_error_logged = False
        if data is None:
            return
        new_connected = data.get("desired_connected")
        if isinstance(new_connected, bool) and new_connected != self.desired_connected:
            self.desired_connected = new_connected
            state_label = "connected" if new_connected else "disconnected"
            log(f"Desired VPN state updated via control API: {state_label}.")
        new_target = data.get("target")
        if isinstance(new_target, str) and new_target.strip() and new_target.strip() != self.target:
            self.target = new_target.strip()
            log(f"Desired VPN target updated via control API: {self.target}.")
        new_protocol = data.get("protocol")
        if isinstance(new_protocol, str) and new_protocol.strip():
            norm_proto = new_protocol.strip().lower()
            if norm_proto in ALLOWED_PROTOCOLS and norm_proto != self.protocol:
                self.protocol = norm_proto
                log(f"Desired VPN protocol updated via control API: {self.protocol}.")

    def is_overall_healthy(self) -> bool:
        if not self.daemon_status.is_healthy():
            return False
        if any(not svc.is_healthy() for svc in self.services):
            return False
        if self._failure_flag.exists():
            return False
        return True

    def _build_health_state(self, *, force_unhealthy: bool = False) -> dict[str, Any]:
        services_map: dict[str, Any] = {"vpn_daemon": self.daemon_status.snapshot()}
        for svc in self.services:
            services_map[svc.name] = svc.snapshot()
        healthy = False if force_unhealthy else self.is_overall_healthy()
        return {
            "healthy": healthy,
            "vpn": {
                "desired_connected": self.desired_connected,
                "connected": self.last_connected,
                "target": self.target,
                "protocol": self.protocol,
                "consecutive_failures": self.vpn_failure_count,
            },
            "services": services_map,
        }

    def write_health_status(self, *, force_unhealthy: bool = False) -> None:
        payload = self._build_health_state(force_unhealthy=force_unhealthy)
        payload["updated_at"] = round(time.time(), 3)
        try:
            _atomic_write_json(self._health_file, payload)
        except OSError as exc:
            log(f"Unable to write health status file {self._health_file}: {exc}")

    def supervise_services(self, *, check_daemon: bool = True) -> None:
        now = time.monotonic()
        if check_daemon:
            was_running = self.daemon_status.running
            if not self.check_daemon():
                self.daemon_status.running = False
                if was_running:
                    log("VPN daemon check failed; attempting recovery.")
                self._attempt_daemon_restart(now)
            else:
                if not was_running:
                    log("VPN daemon check recovered.")
                self.daemon_status.running = True
                self.daemon_status.consecutive_failures = 0
                self.daemon_status.last_error = None
                self.daemon_status.next_restart_at = 0.0

        for svc in self.services:
            svc.check(now)

    def supervise_connection_once(self) -> None:
        with self._try_control_lock() as acquired:
            if not acquired:
                if not self._control_op_deferred:
                    log("Control API operation in progress; deferring supervision tick.")
                self._control_op_deferred = True
                return
            self._control_op_deferred = False
            self.sync_desired_state()
            failure_threshold = _parse_int_env(
                "RECONNECT_FAILURE_THRESHOLD", DEFAULT_RECONNECT_FAILURE_THRESHOLD
            )
            if not self.desired_connected:
                self._enforce_disconnected_locked()
                return

            tun_present = bool(tunnel_interfaces())
            connected = self.check_connected()
            if connected and tun_present:
                self.last_connected = True
                self.vpn_failure_count = 0
                self.clear_failure_flag()
                return

            # Re-check desired state right before reconnecting to prevent a race
            # with a concurrent POST /v1/disconnect.
            self.sync_desired_state()
            if not self.desired_connected:
                self._enforce_disconnected_locked()
                return

        self.last_connected = False
        log(
            "VPN down (no tun*/wg* interface or not connected). "
            f"Attempting reconnect to {self.target}..."
        )
        rc, _ = self.connect_region(self.target)
        self.sync_desired_state()
        if not self.desired_connected:
            self._enforce_disconnected()
            return
        def still_wanted() -> bool:
            self.sync_desired_state()
            return self.desired_connected

        validated = rc == 0 and self.validate_tunnel(self.target, still_wanted=still_wanted)
        if self.stop_event.is_set():
            return
        if not still_wanted():
            self._enforce_disconnected()
            return
        if validated:
            self.sync_desired_state()
            if not self.desired_connected:
                self._enforce_disconnected()
                return
            log("Re-applying network rules after reconnect.")
            self.apply_network_rules_after_connect(strict_lock=False)
            self.vpn_failure_count = 0
            self.clear_failure_flag()
            return

        interval = _parse_float_env(
            "CONNECTION_CHECK_INTERVAL", DEFAULT_CONNECTION_CHECK_INTERVAL, minimum=0.1
        )
        log(f"Reconnection attempt to {self.target} failed. Will retry in {interval:g}s.")
        self.vpn_failure_count += 1
        if failure_threshold > 0 and self.vpn_failure_count >= failure_threshold:
            log(f"Exceeded {failure_threshold} consecutive reconnect failures; flagging unhealthy.")
            self.mark_failure_flag()

    def supervise_loop(self) -> None:
        interval = _parse_float_env(
            "CONNECTION_CHECK_INTERVAL", DEFAULT_CONNECTION_CHECK_INTERVAL, minimum=0.1
        )
        service_tick = min(interval, max(0.05, self._backoff_schedule[0] / 2.0))
        log(f"Entering supervision loop (interval {interval:g}s) to keep {self.target} connected.")
        next_conn_check = 0.0
        next_daemon_check = 0.0
        next_health_write = 0.0
        while not self.stop_event.is_set():
            now = time.monotonic()
            do_daemon_check = now >= next_daemon_check
            self.supervise_services(check_daemon=do_daemon_check)
            if do_daemon_check:
                if self.daemon_status.running:
                    next_daemon_check = now + interval
                else:
                    retry_at = self.daemon_status.next_restart_at
                    next_daemon_check = retry_at if retry_at > now else now + interval
            prev_desired_connected = self.desired_connected
            self.sync_desired_state()
            if not self.desired_connected and prev_desired_connected:
                next_conn_check = now
            if now >= next_conn_check:
                self.supervise_connection_once()
                interval = _parse_float_env(
                    "CONNECTION_CHECK_INTERVAL", DEFAULT_CONNECTION_CHECK_INTERVAL, minimum=0.1
                )
                if self._control_op_deferred:
                    next_conn_check = now + min(interval, service_tick)
                else:
                    next_conn_check = now + interval
                if self.daemon_status.running:
                    next_daemon_check = min(next_daemon_check, now + interval)
                next_health_write = min(next_health_write, now + interval)
            health_state = self._build_health_state()
            if health_state != self._last_health_state or now >= next_health_write:
                self.write_health_status()
                self._last_health_state = health_state
                next_health_write = now + interval
            next_wake = min(next_conn_check, next_daemon_check, next_health_write)
            wait_time = min(service_tick, max(0.05, next_wake - time.monotonic()))
            self.stop_event.wait(wait_time)

    def stop_services(self) -> None:
        if not self.services:
            return
        deadline = time.monotonic() + self._shutdown_timeout
        for svc in reversed(self.services):
            remaining = max(0.2, deadline - time.monotonic())
            svc.stop(timeout=remaining)

    def cleanup(self, *, remove_flags: bool = True) -> None:
        with self._lock:
            if self._cleaned_up:
                return
            self._cleaned_up = True
        self.stop_event.set()
        self.stop_services()
        _remove_file_if_exists(self._pid_file)
        if remove_flags:
            _remove_file_if_exists(self._failure_flag)
            _remove_file_if_exists(self._health_file)
            _remove_file_if_exists(self._desired_state_file)

    def write_pid_file(self) -> None:
        self._pid_file.parent.mkdir(parents=True, exist_ok=True)
        self._pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    runtime = ExpressVPNRuntime()
    override_proc: subprocess.Popen[Any] | None = None

    def handle_signal(signum: int, _frame: Any) -> None:
        runtime.shutdown_signal = signum
        runtime.stop_event.set()
        if override_proc is not None and override_proc.poll() is None:
            try:
                os.killpg(override_proc.pid, signum)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    override_proc.send_signal(signum)
                except OSError:
                    pass

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    if not runtime.has_ctl():
        log("expressvpnctl not found; installation failed.")
        return 1

    preserve_unhealthy_state = False
    try:
        runtime.write_pid_file()
        # Before any child process starts, so none inherits the activation code.
        runtime.load_activation_code()
        runtime.restore_resolver()
        runtime.restart_service()
        if runtime.shutdown_signal is not None:
            sig_name = signal.Signals(runtime.shutdown_signal).name
            log(f"Received {sig_name} during startup; shutting down cleanly.")
            runtime.cleanup(remove_flags=True)
            return 0
        runtime.activate_account()
        if runtime.shutdown_signal is not None:
            sig_name = signal.Signals(runtime.shutdown_signal).name
            log(f"Received {sig_name} during startup; shutting down cleanly.")
            runtime.cleanup(remove_flags=True)
            return 0
        runtime.start_metrics_exporter()
        runtime.configure_preferences()
        if runtime.shutdown_signal is not None:
            sig_name = signal.Signals(runtime.shutdown_signal).name
            log(f"Received {sig_name} during startup; shutting down cleanly.")
            runtime.cleanup(remove_flags=True)
            return 0
        runtime.start_socks_proxy()
        runtime.start_control_server()

        if argv:
            sup_thread = threading.Thread(target=runtime.supervise_loop, daemon=True)
            sup_thread.start()
            log(f"Started supervision loop (thread {sup_thread.name}).")
            try:
                override_proc = subprocess.Popen(argv, start_new_session=True)
                exit_code = override_proc.wait()
            finally:
                runtime.stop_event.set()
                sup_thread.join(timeout=runtime._shutdown_timeout)
                runtime.cleanup(remove_flags=True)
            return exit_code

        runtime.supervise_loop()
        if runtime.shutdown_signal is not None:
            sig_name = signal.Signals(runtime.shutdown_signal).name
            log(f"Received {sig_name}; shutting down supervisor and child services.")
        runtime.cleanup(remove_flags=True)
        return 0
    except SystemExit as exc:
        if runtime.shutdown_signal is not None:
            runtime.cleanup(remove_flags=True)
            return 0
        preserve_unhealthy_state = runtime._failure_flag.exists() or runtime._health_file.exists()
        runtime.cleanup(remove_flags=not preserve_unhealthy_state)
        if isinstance(exc.code, int):
            return exc.code
        return 1 if exc.code else 0
    except Exception as exc:
        log(f"Fatal supervisor error: {type(exc).__name__}: {exc}")
        runtime.cleanup(remove_flags=False)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
