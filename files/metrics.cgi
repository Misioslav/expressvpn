#!/bin/bash
set -euo pipefail
exec python3 - <<'PY'
"""Prometheus metrics exporter for the ExpressVPN container.

This script keeps the legacy CGI contract (headers followed by Prometheus text
format 0.0.4) while hardening state persistence, lock recovery and interface
up detection.  It uses only the Python 3 standard library.
"""

import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

STATE_FILE = "/tmp/expressvpn-metrics.state"
LOCK_PATH = "/tmp/expressvpn-metrics.lock"
SYS_CLASS_NET = "/sys/class/net"
HEALTH_FILE = "/tmp/expressvpn/service-health.json"
RECONNECT_FAILURE_FLAG = "/tmp/expressvpn/reconnect-failure.flag"
HEALTH_FILE_MAX_BYTES = 262144
WHITELISTED_SERVICES = ("vpn_daemon", "metrics", "socks", "control_server")

LOCK_STALE_SECONDS = 30.0
PROCESS_TIMEOUT_SECONDS = 3
STATE_ORDER = (
    "last_state",
    "last_state_ts",
    "connected_since",
    "connect_attempts",
    "connect_failures",
    "state_changes",
    "ctl_errors_total",
)
STATE_DEFAULTS = {
    "last_state": "",
    "last_state_ts": 0,
    "connected_since": 0,
    "connect_attempts": 0,
    "connect_failures": 0,
    "state_changes": 0,
    "ctl_errors_total": 0,
}
ATTEMPT_STATES = {"Connecting", "Reconnecting", "DisconnectingToReconnect"}
FAILURE_STATES = {"Disconnected", "Interrupted"}

# Prometheus text format 0.0.4 metadata, one HELP/TYPE per metric family.
METRIC_METADATA = {
    "expressvpn_connection_status": (
        "gauge",
        "Whether expressvpnctl reports the VPN connection state as Connected (1) or not (0).",
    ),
    "expressvpn_connection_state": (
        "gauge",
        "Current ExpressVPN connection state label (always 1).",
    ),
    "expressvpn_connection_uptime_seconds": (
        "gauge",
        "Seconds since the connection entered the Connected state (0 when not connected).",
    ),
    "expressvpn_last_state_change_timestamp_seconds": (
        "gauge",
        "Unix timestamp of the most recent connection state change.",
    ),
    "expressvpn_state_changes_total": (
        "counter",
        "Total number of observed ExpressVPN connection state changes.",
    ),
    "expressvpn_connect_attempts_total": (
        "counter",
        "Total number of observed VPN connection attempts.",
    ),
    "expressvpn_connect_failures_total": (
        "counter",
        "Total number of observed VPN connection failures.",
    ),
    "expressvpn_connection_info": (
        "gauge",
        "ExpressVPN connection metadata labels (always 1).",
    ),
    "expressvpn_vpn_ip_info": (
        "gauge",
        "ExpressVPN reported VPN IP address label (always 1).",
    ),
    "expressvpn_public_ip_info": (
        "gauge",
        "ExpressVPN reported public IP address label (always 1).",
    ),
    "expressvpn_service_healthy": (
        "gauge",
        "Whether the supervisor service-health report indicates overall health (1) or unhealthy/unknown (0).",
    ),
    "expressvpn_vpn_desired_connected": (
        "gauge",
        "Whether the supervisor desires the VPN to be connected (1) or disconnected (0).",
    ),
    "expressvpn_vpn_connected": (
        "gauge",
        "Whether the supervisor reports the VPN as connected (1) or not (0).",
    ),
    "expressvpn_vpn_consecutive_failures": (
        "gauge",
        "Supervisor-reported consecutive VPN connection failures.",
    ),
    "expressvpn_service_health": (
        "gauge",
        "Supervisor-reported health per managed service (1 healthy, 0 unhealthy/unknown).",
    ),
    "expressvpn_service_running": (
        "gauge",
        "Whether the supervisor reports each managed service as running (1) or not (0).",
    ),
    "expressvpn_service_consecutive_failures": (
        "gauge",
        "Supervisor-reported consecutive failures per managed service.",
    ),
    "expressvpn_service_health_updated_timestamp_seconds": (
        "gauge",
        "Unix timestamp of the supervisor service-health report (0 when missing/invalid).",
    ),
    "expressvpn_reconnect_failure_flag": (
        "gauge",
        "Whether the supervisor reconnect-failure flag file is present (1) or absent (0).",
    ),
    "expressvpn_vpn_interface_info": (
        "gauge",
        "Detected VPN network interface label (always 1 when present, 0 with empty label when absent).",
    ),
    "expressvpn_vpn_interface_up": (
        "gauge",
        "Whether the VPN interface is administratively and operationally up (1) or not (0).",
    ),
    "expressvpn_vpn_interface_mtu_bytes": (
        "gauge",
        "MTU of the detected VPN interface in bytes.",
    ),
    "expressvpn_network_rx_bytes_total": (
        "counter",
        "Total bytes received on the VPN interface.",
    ),
    "expressvpn_network_tx_bytes_total": (
        "counter",
        "Total bytes transmitted on the VPN interface.",
    ),
    "expressvpn_network_rx_packets_total": (
        "counter",
        "Total packets received on the VPN interface.",
    ),
    "expressvpn_network_tx_packets_total": (
        "counter",
        "Total packets transmitted on the VPN interface.",
    ),
    "expressvpn_network_rx_errors_total": (
        "counter",
        "Total receive errors on the VPN interface.",
    ),
    "expressvpn_network_tx_errors_total": (
        "counter",
        "Total transmit errors on the VPN interface.",
    ),
    "expressvpn_network_rx_dropped_total": (
        "counter",
        "Total received packets dropped on the VPN interface.",
    ),
    "expressvpn_network_tx_dropped_total": (
        "counter",
        "Total transmitted packets dropped on the VPN interface.",
    ),
    "expressvpn_metrics_ctl_errors_total": (
        "counter",
        "Total expressvpnctl invocation errors or timeouts observed by the exporter.",
    ),
    "expressvpn_metrics_scrape_duration_seconds": (
        "gauge",
        "Duration of the current metrics scrape rendering in seconds.",
    ),
    "expressvpn_metrics_state_lock_acquired": (
        "gauge",
        "Whether the current scrape acquired the state lock and successfully persisted state (1) or skipped/failed persistence (0).",
    ),
    "expressvpn_metrics_last_scrape_timestamp_seconds": (
        "gauge",
        "Unix timestamp of the current metrics scrape.",
    ),
}


def to_int(value, default=0):
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else 0
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    try:
        parsed = int(text, 10)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else 0


def parse_flags(value):
    text = str(value).strip()
    if not text:
        return 0
    for base in (0, 10):
        try:
            return int(text, base)
        except ValueError:
            continue
    return 0


def escape_label(value):
    """Escape a Prometheus label value per the text exposition format 0.0.4."""
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def metric_block(name, samples):
    kind, help_text = METRIC_METADATA[name]
    return [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}", *samples]


def to_bool_flag(value):
    return 1 if value is True else 0


def to_timestamp(value):
    if isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed) or parsed < 0:
        return 0.0
    return parsed


def load_service_health():
    """Load whitelisted supervisor health signals, defaulting safely on errors."""
    empty_services = {
        name: {"healthy": 0, "running": 0, "consecutive_failures": 0}
        for name in WHITELISTED_SERVICES
    }
    health = {
        "healthy": 0,
        "desired_connected": 0,
        "connected": 0,
        "consecutive_failures": 0,
        "services": empty_services,
        "updated_at": 0.0,
    }
    try:
        with open(HEALTH_FILE, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read(HEALTH_FILE_MAX_BYTES + 1)
    except OSError:
        return health
    if len(raw) > HEALTH_FILE_MAX_BYTES:
        return health
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return health
    if not isinstance(payload, dict):
        return health

    health["healthy"] = to_bool_flag(payload.get("healthy"))
    health["updated_at"] = to_timestamp(payload.get("updated_at"))
    vpn = payload.get("vpn")
    if isinstance(vpn, dict):
        health["desired_connected"] = to_bool_flag(vpn.get("desired_connected"))
        health["connected"] = to_bool_flag(vpn.get("connected"))
        health["consecutive_failures"] = to_int(vpn.get("consecutive_failures"), 0)
    services = payload.get("services")
    if isinstance(services, dict):
        for name in WHITELISTED_SERVICES:
            entry = services.get(name)
            if not isinstance(entry, dict):
                continue
            health["services"][name] = {
                "healthy": to_bool_flag(entry.get("healthy")),
                "running": to_bool_flag(entry.get("running")),
                "consecutive_failures": to_int(entry.get("consecutive_failures"), 0),
            }
    return health


def reconnect_failure_flag():
    try:
        return 1 if os.path.isfile(RECONNECT_FAILURE_FLAG) else 0
    except OSError:
        return 0


def pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # A zombie process still answers kill(pid, 0); treat it as a dead owner.
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
        rparen = data.rfind(")")
        if rparen != -1:
            fields = data[rparen + 2 :].split()
            if fields and fields[0] in ("Z", "X"):
                return False
    except OSError:
        pass
    return True


def acquire_guard(timeout=2.0):
    """Serialize lock acquisition/recovery with an advisory flock on /tmp.

    This prevents two concurrent scrapes from stealing or replacing each
    other's live lock.  The guard is only held briefly around lock metadata
    operations and is automatically released if a process crashes.
    """
    parent = os.path.dirname(LOCK_PATH) or "/"
    try:
        fd = os.open(parent, os.O_RDONLY)
    except OSError:
        return None
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return None
            time.sleep(0.01)


def release_guard(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def parse_owner_text(text):
    """Parse owner metadata from JSON, key=value, or a bare PID."""
    text = text.strip()
    if not text:
        return 0, 0.0
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        obj = None
    if isinstance(obj, dict):
        pid = to_int(obj.get("pid", obj.get("owner_pid", obj.get("ownerPid", 0))), 0)
        ts_raw = obj.get("ts", obj.get("timestamp", obj.get("time", 0)))
        try:
            ts = float(ts_raw)
        except (TypeError, ValueError):
            ts = 0.0
        return pid, ts if ts > 0 else 0.0
    pid = 0
    ts = 0.0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"^(?:pid|owner_pid|ownerPid)\s*[=: ]\s*(\d+)$", line)
        if match:
            pid = to_int(match.group(1), 0)
            continue
        match = re.match(r"^(?:ts|timestamp|time)\s*[=: ]\s*([0-9]+(?:\.[0-9]+)?)$", line)
        if match:
            try:
                ts = float(match.group(1))
            except ValueError:
                ts = 0.0
            continue
    if pid > 0 or ts > 0:
        return pid, ts
    if re.fullmatch(r"\d+", text):
        return to_int(text, 0), 0.0
    return 0, 0.0


def read_lock_owner(lock_path):
    """Return (pid, timestamp) for the current lock owner, if determinable."""
    try:
        st = os.lstat(lock_path)
    except OSError:
        return 0, 0.0
    if stat.S_ISDIR(st.st_mode):
        for name in ("owner.json", "owner", "pid", "owner.pid", "meta.json"):
            candidate = os.path.join(lock_path, name)
            try:
                with open(candidate, "r", encoding="utf-8", errors="replace") as fh:
                    pid, ts = parse_owner_text(fh.read(4096))
            except OSError:
                continue
            if pid > 0 or ts > 0:
                return pid, ts
        return 0, 0.0
    try:
        with open(lock_path, "r", encoding="utf-8", errors="replace") as fh:
            pid, ts = parse_owner_text(fh.read(4096))
    except OSError:
        return 0, 0.0
    if pid > 0 and ts <= 0:
        ts = st.st_mtime
    return pid, ts


def lock_is_stale(lock_path):
    try:
        os.lstat(lock_path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    pid, ts = read_lock_owner(lock_path)
    if pid <= 0:
        # Missing/corrupt owner metadata (including legacy empty mkdir locks)
        # is treated as stale once the guard is held.
        return True
    if not pid_alive(pid):
        return True
    now = time.time()
    if ts <= 0:
        try:
            ts = os.lstat(lock_path).st_mtime
        except OSError:
            ts = 0.0
    age = now - ts if ts > 0 else float("inf")
    return age > LOCK_STALE_SECONDS


def remove_lock_path(lock_path):
    try:
        if os.path.isdir(lock_path) and not os.path.islink(lock_path):
            shutil.rmtree(lock_path)
        else:
            os.unlink(lock_path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def acquire_lock():
    token = uuid.uuid4().hex
    guard = acquire_guard()
    if guard is None:
        return False, None
    try:
        parent = os.path.dirname(LOCK_PATH) or "."
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            pass
        if os.path.lexists(LOCK_PATH):
            if not lock_is_stale(LOCK_PATH):
                return False, None
            remove_lock_path(LOCK_PATH)
        try:
            os.mkdir(LOCK_PATH)
        except FileExistsError:
            if os.path.lexists(LOCK_PATH) and lock_is_stale(LOCK_PATH):
                remove_lock_path(LOCK_PATH)
                try:
                    os.mkdir(LOCK_PATH)
                except OSError:
                    return False, None
            else:
                return False, None
        except OSError:
            return False, None
        try:
            owner_path = os.path.join(LOCK_PATH, "owner.json")
            with open(owner_path, "w", encoding="utf-8") as fh:
                json.dump({"pid": os.getpid(), "ts": time.time(), "token": token}, fh)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            remove_lock_path(LOCK_PATH)
            return False, None
        return True, token
    finally:
        release_guard(guard)


def release_lock(token):
    if not token:
        return
    guard = acquire_guard(timeout=1.0)
    try:
        if not os.path.isdir(LOCK_PATH) or os.path.islink(LOCK_PATH):
            return
        owner_path = os.path.join(LOCK_PATH, "owner.json")
        try:
            with open(owner_path, "r", encoding="utf-8", errors="replace") as fh:
                owner = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(owner, dict) or owner.get("token") != token:
            return
        remove_lock_path(LOCK_PATH)
    finally:
        release_guard(guard)


def load_state():
    state = dict(STATE_DEFAULTS)
    try:
        with open(STATE_FILE, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.rstrip("\r\n")
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if key not in STATE_DEFAULTS:
                    continue
                if key == "last_state":
                    state[key] = value
                else:
                    state[key] = to_int(value, STATE_DEFAULTS[key])
    except OSError:
        return dict(STATE_DEFAULTS)
    return state


def write_state_atomic(state):
    content = "".join(f"{key}={state.get(key, STATE_DEFAULTS[key])}\n" for key in STATE_ORDER)
    parent = os.path.dirname(STATE_FILE) or "."
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError:
        pass
    fd = None
    tmp_path = None
    success = False
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".expressvpn-metrics-", suffix=".tmp", dir=parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = None
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp_path, 0o644)
        except OSError:
            pass
        os.replace(tmp_path, STATE_FILE)
        tmp_path = None
        success = True
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except OSError:
        success = False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return success


def run_ctl(args, stats=None):
    try:
        proc = subprocess.run(
            ["expressvpnctl", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=PROCESS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        if stats is not None:
            stats["ctl_errors"] = stats.get("ctl_errors", 0) + 1
        return ""
    if proc.returncode != 0 and stats is not None:
        stats["ctl_errors"] = stats.get("ctl_errors", 0) + 1
    return proc.stdout or ""


def run_ctl_trim(args, stats=None):
    return run_ctl(args, stats).strip()


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def detect_vpn_interface():
    vpn_if = os.environ.get("METRICS_VPN_IF", "")
    if vpn_if:
        return vpn_if
    if os.path.isdir(os.path.join(SYS_CLASS_NET, "tun0")):
        return "tun0"
    try:
        proc = subprocess.run(
            ["ip", "-o", "link", "show"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=PROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        output = proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        output = ""
    for line in output.splitlines():
        if re.search(r"tun[0-9]+", line):
            parts = line.split(": ")
            if len(parts) >= 2:
                return parts[1].strip()
    return ""


def interface_is_up(base_path):
    """Best-effort interface up check using standard Linux sysfs signals.

    TUN devices commonly report operstate "unknown" while attached.  We treat
    the interface as up when:
      - operstate is "up"; or
      - operstate is "unknown"/missing and carrier is "1"; or
      - operstate is "unknown"/missing, carrier is not "0", and flags has IFF_UP.

    Live tunnel validation is deferred to manual acceptance (E06 6.4).
    """
    operstate = read_text(os.path.join(base_path, "operstate")).lower()
    carrier = read_text(os.path.join(base_path, "carrier"))
    flags = parse_flags(read_text(os.path.join(base_path, "flags")))
    admin_up = bool(flags & 0x1)
    if operstate == "up":
        return 1
    if operstate in ("", "unknown"):
        if carrier == "1":
            return 1
        if carrier == "0":
            return 0
        if admin_up:
            return 1
    return 0


def render_metrics(lock_acquired=False):
    scrape_started = time.monotonic()
    state = load_state()
    persisted_ctl_errors = state["ctl_errors_total"]
    now_ts = int(time.time())
    metrics_stats = {"ctl_errors": 0}

    connection_state = run_ctl_trim(["get", "connectionstate"], metrics_stats)
    connected = 1 if connection_state == "Connected" else 0

    protocol_label = run_ctl_trim(["get", "protocol"], metrics_stats)
    network_lock_label = run_ctl_trim(["get", "networklock"], metrics_stats)
    vpn_ip_label = run_ctl_trim(["get", "vpnip"], metrics_stats)
    public_ip_label = run_ctl_trim(["get", "pubip"], metrics_stats)
    server_label = run_ctl_trim(["get", "region"], metrics_stats)

    status_output = run_ctl(["status"], metrics_stats)
    connected_server_label = ""
    for line in status_output.splitlines():
        match = re.match(r"^Connected to[: ]+", line)
        if match:
            connected_server_label = line[match.end() :].strip()
            break
    if not connected_server_label:
        connected_server_label = server_label

    if lock_acquired:
        state["ctl_errors_total"] = persisted_ctl_errors + metrics_stats["ctl_errors"]

    # Update stateful counters and timestamps (persisted only by lock owner).
    if connection_state:
        last_state = state["last_state"]
        if connection_state != last_state:
            state["state_changes"] += 1
            state["last_state_ts"] = now_ts
        if connection_state == "Connected":
            if last_state != "Connected":
                state["connected_since"] = now_ts
        elif last_state == "Connected":
            state["connected_since"] = 0
        if connection_state in ATTEMPT_STATES and last_state != connection_state:
            state["connect_attempts"] += 1
        if last_state in ATTEMPT_STATES and connection_state in FAILURE_STATES:
            state["connect_failures"] += 1
        state["last_state"] = connection_state

    connection_uptime = 0
    if connected == 1 and state["connected_since"] > 0:
        connection_uptime = max(0, now_ts - state["connected_since"])

    if not protocol_label:
        protocol_label = os.environ.get("PROTOCOL", "")
    if not network_lock_label:
        network_lock_label = ""

    lines = []
    lines.extend(
        metric_block(
            "expressvpn_connection_status",
            [f"expressvpn_connection_status {connected}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_connection_state",
            ['expressvpn_connection_state{state="%s"} 1' % escape_label(connection_state)],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_connection_uptime_seconds",
            [f"expressvpn_connection_uptime_seconds {connection_uptime}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_last_state_change_timestamp_seconds",
            [f"expressvpn_last_state_change_timestamp_seconds {state['last_state_ts']}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_state_changes_total",
            [f"expressvpn_state_changes_total {state['state_changes']}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_connect_attempts_total",
            [f"expressvpn_connect_attempts_total {state['connect_attempts']}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_connect_failures_total",
            [f"expressvpn_connect_failures_total {state['connect_failures']}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_connection_info",
            [
                'expressvpn_connection_info{server="%s",connected_server="%s",protocol="%s",network_lock="%s"} 1'
                % (
                    escape_label(server_label),
                    escape_label(connected_server_label),
                    escape_label(protocol_label),
                    escape_label(network_lock_label),
                )
            ],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_vpn_ip_info",
            ['expressvpn_vpn_ip_info{ip="%s"} 1' % escape_label(vpn_ip_label)],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_public_ip_info",
            ['expressvpn_public_ip_info{ip="%s"} 1' % escape_label(public_ip_label)],
        )
    )

    health = load_service_health()
    lines.extend(
        metric_block(
            "expressvpn_service_healthy",
            [f"expressvpn_service_healthy {health['healthy']}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_vpn_desired_connected",
            [f"expressvpn_vpn_desired_connected {health['desired_connected']}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_vpn_connected",
            [f"expressvpn_vpn_connected {health['connected']}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_vpn_consecutive_failures",
            [f"expressvpn_vpn_consecutive_failures {health['consecutive_failures']}"],
        )
    )
    service_samples = []
    for service in WHITELISTED_SERVICES:
        service_state = health["services"][service]
        escaped_service = escape_label(service)
        service_samples.extend(
            [
                'expressvpn_service_health{service="%s"} %s'
                % (escaped_service, service_state["healthy"]),
                'expressvpn_service_running{service="%s"} %s'
                % (escaped_service, service_state["running"]),
                'expressvpn_service_consecutive_failures{service="%s"} %s'
                % (escaped_service, service_state["consecutive_failures"]),
            ]
        )
    # Emit per-service families grouped separately to keep metric families
    # contiguous as required by the text exposition format.
    lines.extend(
        metric_block(
            "expressvpn_service_health",
            [s for s in service_samples if s.startswith("expressvpn_service_health{")],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_service_running",
            [s for s in service_samples if s.startswith("expressvpn_service_running{")],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_service_consecutive_failures",
            [s for s in service_samples if s.startswith("expressvpn_service_consecutive_failures{")],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_service_health_updated_timestamp_seconds",
            [
                "expressvpn_service_health_updated_timestamp_seconds %.3f"
                % health["updated_at"]
            ],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_reconnect_failure_flag",
            [f"expressvpn_reconnect_failure_flag {reconnect_failure_flag()}"],
        )
    )

    vpn_if = detect_vpn_interface()
    if vpn_if and os.path.isdir(os.path.join(SYS_CLASS_NET, vpn_if, "statistics")):
        iface_dir = os.path.join(SYS_CLASS_NET, vpn_if)
        stats_dir = os.path.join(iface_dir, "statistics")
        rx_bytes = to_int(read_text(os.path.join(stats_dir, "rx_bytes")), 0)
        tx_bytes = to_int(read_text(os.path.join(stats_dir, "tx_bytes")), 0)
        rx_pkts = to_int(read_text(os.path.join(stats_dir, "rx_packets")), 0)
        tx_pkts = to_int(read_text(os.path.join(stats_dir, "tx_packets")), 0)
        rx_errors = to_int(read_text(os.path.join(stats_dir, "rx_errors")), 0)
        tx_errors = to_int(read_text(os.path.join(stats_dir, "tx_errors")), 0)
        rx_dropped = to_int(read_text(os.path.join(stats_dir, "rx_dropped")), 0)
        tx_dropped = to_int(read_text(os.path.join(stats_dir, "tx_dropped")), 0)
        mtu = to_int(read_text(os.path.join(iface_dir, "mtu")), 0)
        vpn_if_up = interface_is_up(iface_dir)

        escaped_if = escape_label(vpn_if)
        lines.extend(
            metric_block(
                "expressvpn_vpn_interface_info",
                ['expressvpn_vpn_interface_info{interface="%s"} 1' % escaped_if],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_vpn_interface_up",
                ['expressvpn_vpn_interface_up{interface="%s"} %s' % (escaped_if, vpn_if_up)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_vpn_interface_mtu_bytes",
                ['expressvpn_vpn_interface_mtu_bytes{interface="%s"} %s' % (escaped_if, mtu)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_rx_bytes_total",
                ['expressvpn_network_rx_bytes_total{interface="%s"} %s' % (escaped_if, rx_bytes)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_tx_bytes_total",
                ['expressvpn_network_tx_bytes_total{interface="%s"} %s' % (escaped_if, tx_bytes)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_rx_packets_total",
                ['expressvpn_network_rx_packets_total{interface="%s"} %s' % (escaped_if, rx_pkts)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_tx_packets_total",
                ['expressvpn_network_tx_packets_total{interface="%s"} %s' % (escaped_if, tx_pkts)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_rx_errors_total",
                ['expressvpn_network_rx_errors_total{interface="%s"} %s' % (escaped_if, rx_errors)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_tx_errors_total",
                ['expressvpn_network_tx_errors_total{interface="%s"} %s' % (escaped_if, tx_errors)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_rx_dropped_total",
                ['expressvpn_network_rx_dropped_total{interface="%s"} %s' % (escaped_if, rx_dropped)],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_network_tx_dropped_total",
                ['expressvpn_network_tx_dropped_total{interface="%s"} %s' % (escaped_if, tx_dropped)],
            )
        )
    else:
        lines.extend(
            metric_block(
                "expressvpn_vpn_interface_info",
                ['expressvpn_vpn_interface_info{interface=""} 0'],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_vpn_interface_up",
                ['expressvpn_vpn_interface_up{interface=""} 0'],
            )
        )
        lines.extend(
            metric_block(
                "expressvpn_vpn_interface_mtu_bytes",
                ['expressvpn_vpn_interface_mtu_bytes{interface=""} 0'],
            )
        )

    scrape_duration = max(0.0, time.monotonic() - scrape_started)
    self_meta = {
        "persisted_ctl_errors": persisted_ctl_errors,
        "current_ctl_errors": metrics_stats["ctl_errors"],
        "scrape_duration": scrape_duration,
        "now_ts": now_ts,
    }
    return state, lines, self_meta


def append_self_metrics(lines, *, persisted_ctl_errors, current_ctl_errors, persisted, scrape_duration, now_ts):
    # Only report increments that were durably written by this scrape; otherwise
    # use the last persisted total so counter values never move backwards.
    ctl_errors_total = persisted_ctl_errors + (current_ctl_errors if persisted else 0)
    lines.extend(
        metric_block(
            "expressvpn_metrics_ctl_errors_total",
            [f"expressvpn_metrics_ctl_errors_total {ctl_errors_total}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_metrics_scrape_duration_seconds",
            ["expressvpn_metrics_scrape_duration_seconds %.6f" % scrape_duration],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_metrics_state_lock_acquired",
            [f"expressvpn_metrics_state_lock_acquired {1 if persisted else 0}"],
        )
    )
    lines.extend(
        metric_block(
            "expressvpn_metrics_last_scrape_timestamp_seconds",
            [f"expressvpn_metrics_last_scrape_timestamp_seconds {now_ts}"],
        )
    )


def main():
    method = os.environ.get("REQUEST_METHOD", "GET").strip().upper() or "GET"
    if method != "GET":
        sys.stdout.write(
            "Status: 405 Method Not Allowed\r\n"
            "Content-Type: text/plain\r\n"
            "Allow: GET\r\n\r\n"
            "method not allowed"
        )
        sys.stdout.flush()
        return

    acquired = False
    token = None
    try:
        acquired, token = acquire_lock()
        state, lines, self_meta = render_metrics(lock_acquired=acquired)
        persisted = False
        if acquired:
            persisted = write_state_atomic(state)
        append_self_metrics(
            lines,
            persisted_ctl_errors=self_meta["persisted_ctl_errors"],
            current_ctl_errors=self_meta["current_ctl_errors"],
            persisted=persisted,
            scrape_duration=self_meta["scrape_duration"],
            now_ts=self_meta["now_ts"],
        )
        body = "Content-Type: text/plain; version=0.0.4\n\n" + "\n".join(lines) + "\n"
        sys.stdout.write(body)
        sys.stdout.flush()
    finally:
        if acquired:
            release_lock(token)


if __name__ == "__main__":
    main()
PY
