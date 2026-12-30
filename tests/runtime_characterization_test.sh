#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
tmp=$(mktemp -d)
local_http_pid=""
local_ctrl_pid=""

cleanup() {
  local rc=$?
  if [[ -n "${local_http_pid:-}" ]]; then
    kill "$local_http_pid" 2>/dev/null || true
    wait "$local_http_pid" 2>/dev/null || true
  fi
  if [[ -n "${local_ctrl_pid:-}" ]]; then
    kill "$local_ctrl_pid" 2>/dev/null || true
    wait "$local_ctrl_pid" 2>/dev/null || true
  fi
  rm -rf "$tmp"
  exit "$rc"
}
trap cleanup EXIT

mkdir -p "$tmp/bin" "$tmp/expressvpn" "$tmp/etc/init.d" "$tmp/sys/class/net" "$tmp/tmp/expressvpn" "$tmp/logs"

# Stage runtime scripts in a sandboxed root so hardcoded container paths
# (/expressvpn, /etc/resolv.conf, /etc/init.d, /sys/class/net, /tmp/expressvpn*)
# resolve inside $tmp without modifying production scripts under files/.
python3 - "$repo_root/files" "$tmp" <<'PY'
import pathlib, re, sys

src_dir = pathlib.Path(sys.argv[1])
tmp_dir = pathlib.Path(sys.argv[2])
dst_dir = tmp_dir / "expressvpn"

replacements = [
    ("/tmp/expressvpn/reconnect-failure.flag", str(tmp_dir / "tmp/expressvpn/reconnect-failure.flag")),
    ("/tmp/expressvpn-metrics.state", str(tmp_dir / "tmp/expressvpn-metrics.state")),
    ("/tmp/expressvpn-metrics.lock", str(tmp_dir / "tmp/expressvpn-metrics.lock")),
    ("/tmp/metrics-httpd.log", str(tmp_dir / "tmp/metrics-httpd.log")),
    ("/tmp/metrics-socat.log", str(tmp_dir / "tmp/metrics-socat.log")),
    ("/etc/init.d/expressvpn", str(tmp_dir / "etc/init.d/expressvpn")),
    ("/etc/resolv.conf", str(tmp_dir / "etc/resolv.conf")),
    ("/sys/class/net", str(tmp_dir / "sys/class/net")),
    ("/expressvpn", str(dst_dir)),
]
mapping = dict(replacements)
pattern = re.compile("|".join(re.escape(k) for k, _ in replacements))

for item in src_dir.iterdir():
    if item.is_file():
        content = pattern.sub(lambda m: mapping[m.group(0)], item.read_text())
        target = dst_dir / item.name
        target.write_text(content)
        target.chmod(item.stat().st_mode)
PY

# Provide portable GNU-compatible stat wrapper on macOS for control-server.sh (-c %Y).
cat >"$tmp/bin/stat" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-c" && "${2:-}" == "%Y" && -n "${3:-}" ]]; then
  python3 -c 'import os, sys; print(int(os.stat(sys.argv[1]).st_mtime))' "$3"
  exit $?
fi
for candidate in /usr/bin/stat /bin/stat; do
  if [[ -x "$candidate" ]]; then
    exec "$candidate" "$@"
  fi
done
exit 1
EOF

# Fake expressvpnctl with configurable state/responses via env.
cat >"$tmp/bin/expressvpnctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_CTL_LOG:?}"

case "${1:-}" in
  --timeout)
    shift 2
    ;;
esac

case "${1:-}" in
  status)
    if [[ "${FAKE_CTL_STATUS_FAIL:-0}" == "1" ]]; then
      exit 1
    fi
    printf '%s\n' "${FAKE_CTL_STATUS_OUT:-Connected to Germany - Frankfurt - 1}"
    ;;
  login)
    if [[ -n "${FAKE_CTL_LOGIN_OUT:-}" ]]; then
      printf '%s\n' "${FAKE_CTL_LOGIN_OUT}"
    fi
    exit "${FAKE_CTL_LOGIN_EXIT:-0}"
    ;;
  background)
    exit "${FAKE_CTL_BACKGROUND_EXIT:-0}"
    ;;
  connect)
    target="${2:-}"
    if [[ -n "${FAKE_CTL_CONNECT_FAIL_PATTERN:-}" && "$target" == ${FAKE_CTL_CONNECT_FAIL_PATTERN} ]]; then
      echo "Cannot find region ${target}" >&2
      exit 1
    fi
    if [[ "${FAKE_CTL_CONNECT_FAIL:-0}" == "1" ]]; then
      echo "${FAKE_CTL_CONNECT_ERR:-Connection failed}" >&2
      exit 1
    fi
    printf 'Connected to %s\n' "$target"
    ;;
  disconnect)
    if [[ "${FAKE_CTL_DISCONNECT_FAIL:-0}" == "1" ]]; then
      echo "Disconnect failed" >&2
      exit 1
    fi
    echo "Disconnected"
    ;;
  set)
    key="${2:-}"
    val="${3:-}"
    if [[ -n "${FAKE_CTL_SET_FAIL_KEY:-}" && "$key" == "${FAKE_CTL_SET_FAIL_KEY}" ]]; then
      echo "Failed to set ${key}" >&2
      exit 1
    fi
    if [[ "$key" == "region" && -n "${FAKE_CTL_SET_REGION_FAIL_PATTERN:-}" && "$val" == ${FAKE_CTL_SET_REGION_FAIL_PATTERN} ]]; then
      exit 1
    fi
    exit 0
    ;;
  get)
    key="${2:-}"
    case "$key" in
      connectionstate)
        if [[ -n "${FAKE_CTL_STATE_FILE:-}" && -f "${FAKE_CTL_STATE_FILE}" ]]; then
          cat "${FAKE_CTL_STATE_FILE}"
        else
          printf '%s\n' "${FAKE_CTL_CONNECTIONSTATE:-Connected}"
        fi
        ;;
      smart)
        if [[ -n "${FAKE_CTL_SMART_SEQ_FILE:-}" ]]; then
          count=0
          [[ -f "$FAKE_CTL_SMART_SEQ_FILE" ]] && count=$(cat "$FAKE_CTL_SMART_SEQ_FILE")
          count=$((count + 1))
          printf '%s' "$count" > "$FAKE_CTL_SMART_SEQ_FILE"
          if [[ "$count" -eq 1 ]]; then
            echo "smart-init"
          else
            echo "germany-frankfurt-1"
          fi
        else
          printf '%s\n' "${FAKE_CTL_SMART:-}"
        fi
        ;;
      region) printf '%s\n' "${FAKE_CTL_REGION:-germany-frankfurt-1}" ;;
      protocol) printf '%s\n' "${FAKE_CTL_PROTOCOL:-lightwayudp}" ;;
      networklock) printf '%s\n' "${FAKE_CTL_NETWORKLOCK:-true}" ;;
      allowlan) printf '%s\n' "${FAKE_CTL_ALLOWLAN:-true}" ;;
      vpnip) printf '%s\n' "${FAKE_CTL_VPNIP:-10.8.0.2}" ;;
      pubip) printf '%s\n' "${FAKE_CTL_PUBIP:-198.51.100.42}" ;;
      regions)
        if [[ "${FAKE_CTL_REGIONS_FAIL:-0}" == "1" ]]; then
          exit 1
        fi
        printf 'smart\ngermany-frankfurt-1\nusa-new-york-1\n'
        ;;
    esac
    ;;
esac
EOF

cat >"$tmp/bin/iptables" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_IPTABLES_LOG:?}"
rules_file="${FAKE_IPTABLES_CHAIN_FILE:?}.rules"
if [[ "${1:-}" == "-S" && "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
  if [[ -f "${FAKE_IPTABLES_CHAIN_FILE:?}" ]]; then
    exit 0
  fi
  exit 1
fi
if [[ "${1:-}" == "-N" && "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
  touch "${FAKE_IPTABLES_CHAIN_FILE:?}"
  : >"$rules_file"
  exit 0
fi
if [[ "${1:-}" == "-C" && "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
  chain="$2"
  shift 2
  if [[ -f "$rules_file" ]] && grep -Fxq -- "$chain $*" "$rules_file"; then
    exit 0
  fi
  exit 1
fi
if [[ "${1:-}" == "-A" && "${2:-}" == "xvpn_dns_ip_exceptions" ]]; then
  chain="$2"
  shift 2
  printf '%s %s\n' "$chain" "$*" >> "$rules_file"
  exit 0
fi
if [[ "${1:-}" == "-C" && "${2:-}" == "OUTPUT" ]]; then
  if [[ -f "${FAKE_IPTABLES_ATTACHED_FILE:?}" ]]; then
    exit 0
  fi
  exit 1
fi
if [[ "${1:-}" == "-I" && "${2:-}" == "OUTPUT" ]]; then
  touch "${FAKE_IPTABLES_ATTACHED_FILE:?}"
  exit 0
fi
if [[ "${1:-}" == "-D" && "${2:-}" == "OUTPUT" ]]; then
  rm -f "${FAKE_IPTABLES_ATTACHED_FILE:?}"
  exit 0
fi
if [[ "${1:-}" == "-C" && "${2:-}" == "INPUT" ]]; then
  exit 1
fi
exit 0
EOF

cat >"$tmp/bin/ip" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_IP_LOG:?}"
if [[ "${1:-}" == "route" && "${2:-}" == "show" && "${3:-}" == "default" ]]; then
  printf 'default via 172.17.0.1 dev eth0\n'
  exit 0
fi
if [[ "${1:-}" == "-o" && "${2:-}" == "link" && "${3:-}" == "show" ]]; then
  printf '%s\n' "${FAKE_IP_LINKS:-}"
  exit 0
fi
exit 0
EOF

cat >"$tmp/bin/getent" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_GETENT_LOG:?}"
if [[ "${1:-}" == "ahostsv4" ]]; then
  if [[ -n "${FAKE_GETENT_V4:-}" ]]; then
    printf '%s STREAM %s\n' "${FAKE_GETENT_V4}" "${2:-}"
    exit 0
  fi
  exit 2
fi
if [[ "${1:-}" == "hosts" ]]; then
  if [[ -n "${FAKE_GETENT_ANY:-}" ]]; then
    printf '%s %s\n' "${FAKE_GETENT_ANY}" "${2:-}"
    exit 0
  fi
  exit 2
fi
exit 2
EOF

cat >"$tmp/bin/curl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_CURL_LOG:?}"
if [[ "${FAKE_CURL_FAIL:-0}" == "1" ]]; then
  exit 22
fi
real_curl=""
for c in /usr/bin/curl /opt/homebrew/bin/curl; do
  if [[ -x "$c" ]]; then
    real_curl="$c"
    break
  fi
done
# Rewrite external ipinfo.io / hc-ping.com URLs to our local HTTP test server.
args=()
for arg in "$@"; do
  case "$arg" in
    https://ipinfo.io)
      args+=("${LOCAL_HTTP_BASE:?}/ipinfo")
      ;;
    https://ipinfo.io/ip)
      args+=("${LOCAL_HTTP_BASE:?}/ipinfo/ip")
      ;;
    https://hc-ping.com/*)
      suffix="${arg#https://hc-ping.com}"
      args+=("${LOCAL_HTTP_BASE:?}/hc${suffix}")
      ;;
    *)
      args+=("$arg")
      ;;
  esac
done
exec "$real_curl" "${args[@]}"
EOF

cat >"$tmp/bin/microsocks" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_MICROSOCKS_LOG:?}"
has_auth_once=0
has_whitelist=0
has_user=0
has_pass=0
socks_ip="0.0.0.0"
socks_port="1080"
while [[ $# -gt 0 ]]; do
  case "$1" in
    -1) has_auth_once=1 ;;
    -w) has_whitelist=1; shift ;;
    -u) has_user=1; shift ;;
    -P) has_pass=1; shift ;;
    -i) socks_ip="${2:-0.0.0.0}"; shift ;;
    -p) socks_port="${2:-1080}"; shift ;;
  esac
  shift
done
# Match upstream rofl0r/microsocks requirement: -1/-w require -u and -P.
if [[ ($has_auth_once -eq 1 || $has_whitelist -eq 1) && ($has_user -eq 0 || $has_pass -eq 0) ]]; then
  echo "error: -1/-w options must be used together with user/pass" >&2
  exit 1
fi
if [[ "${FAKE_SOCKS_NO_LISTEN:-0}" == "1" ]]; then
  trap 'exit 0' TERM INT
  while true; do sleep 0.1; done
fi
exec python3 - "$socks_ip" "$socks_port" <<'PY'
import signal, socket, sys, time
host = sys.argv[1]
port = int(sys.argv[2])
if host in ("", "0.0.0.0", "*"):
    host = "127.0.0.1"
elif host in ("::", "::0"):
    host = "::1"
family = socket.AF_INET6 if ":" in host else socket.AF_INET
srv = socket.socket(family, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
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
EOF

cat >"$tmp/bin/cloudflare-speed-cli" <<'EOF'
#!/usr/bin/env bash
if [[ "${FAKE_SPEED_FAIL:-0}" == "1" ]]; then
  echo "network error" >&2
  exit 1
fi
printf '{"download_mbps":250.5,"upload_mbps":45.2,"latency_ms":12.3}\nSaved: /tmp/speed.json\n'
EOF

cat >"$tmp/bin/service" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_SERVICE_LOG:?}"
if [[ "${2:-}" == "start" && "${FAKE_SERVICE_START_FAIL:-0}" == "1" ]]; then
  echo "service start failed" >&2
  exit 1
fi
echo "expressvpn-service $*"
EOF

cat >"$tmp/bin/umount" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF

cat >"$tmp/bin/uname" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-r" ]]; then
  printf '%s\n' "${FAKE_UNAME_R:-6.1.0-18-amd64}"
  exit 0
fi
exec /usr/bin/uname "$@"
EOF

cat >"$tmp/bin/busybox" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_BUSYBOX_LOG:?}"
if [[ "${FAKE_BUSYBOX_FAIL:-0}" == "1" ]]; then
  echo "bind: Permission denied" >&2
  exit 1
fi
sleep 5 &
wait
EOF

cat >"$tmp/bin/socat" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_SOCAT_LOG:?}"
sleep 5 &
wait
EOF

cat >"$tmp/etc/init.d/expressvpn-service" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF

printf 'nameserver 10.255.0.1\nnameserver 1.1.1.1\n' > "$tmp/etc/resolv.conf"

chmod +x "$tmp/bin/"* "$tmp/etc/init.d/expressvpn-service"

# Start local HTTP test server (serves /ipinfo, /ipinfo/ip, /hc/* and records requests).
cat >"$tmp/local_http.py" <<'PY'
import http.server, json, os, sys

log_path = sys.argv[1]
port_file = sys.argv[2]

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass
    def do_GET(self):
        entry = {
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
        }
        with open(log_path, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
        if self.path == "/ipinfo":
            body = json.dumps({
                "ip": os.environ.get("LOCAL_IPINFO_IP", "198.51.100.42"),
                "country": "DE",
                "city": "Berlin",
                "org": "AS64512 Example VPN",
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/ipinfo/ip":
            body = os.environ.get("LOCAL_IPINFO_IP", "198.51.100.42").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/hc"):
            body = b"OK"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
with open(port_file, "w") as fh:
    fh.write(str(server.server_address[1]))
server.serve_forever()
PY

python3 "$tmp/local_http.py" "$tmp/logs/local_http.jsonl" "$tmp/http_port" &
local_http_pid=$!
for _ in $(seq 1 50); do
  [[ -s "$tmp/http_port" ]] && break
  sleep 0.05
done
LOCAL_HTTP_BASE="http://127.0.0.1:$(cat "$tmp/http_port")"

# Start local TCP socket bridge to staged control-server.sh --handle so real curl
# exercises HTTP over TCP without socat on the host.
cat >"$tmp/local_ctrl.py" <<'PY'
import os, socket, subprocess, sys, threading

ctrl_script = sys.argv[1]
port_file = sys.argv[2]

def handle_client(conn):
    try:
        conn.settimeout(5)
        buf = b""
        while b"\r\n\r\n" not in buf and b"\n\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        sep = b"\r\n\r\n" if b"\r\n\r\n" in buf else b"\n\n"
        if sep in buf:
            head, rest = buf.split(sep, 1)
            cl = 0
            for line in head.decode(errors="replace").splitlines()[1:]:
                if line.lower().startswith("content-length:"):
                    val = line.split(":", 1)[1].strip()
                    if val.isdigit():
                        cl = int(val)
            while len(rest) < cl:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                rest += chunk
            payload = head + sep + rest[:cl]
        else:
            payload = buf

        proc = subprocess.run(
            ["bash", ctrl_script, "--handle"],
            input=payload,
            capture_output=True,
            timeout=10,
        )
        if proc.stdout:
            conn.sendall(proc.stdout)
    finally:
        conn.close()

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 0))
srv.listen(16)
with open(port_file, "w") as fh:
    fh.write(str(srv.getsockname()[1]))

while True:
    conn, _ = srv.accept()
    t = threading.Thread(target=handle_client, args=(conn,), daemon=True)
    t.start()
PY

export PATH="$tmp/bin:$PATH"
export LOCAL_HTTP_BASE
export FAKE_CTL_LOG="$tmp/logs/ctl.log"
export FAKE_IPTABLES_LOG="$tmp/logs/iptables.log"
export FAKE_IPTABLES_CHAIN_FILE="$tmp/logs/iptables_chain"
export FAKE_IPTABLES_ATTACHED_FILE="$tmp/logs/iptables_attached"
export FAKE_IP_LOG="$tmp/logs/ip.log"
export FAKE_GETENT_LOG="$tmp/logs/getent.log"
export FAKE_CURL_LOG="$tmp/logs/curl.log"
export FAKE_MICROSOCKS_LOG="$tmp/logs/microsocks.log"
export FAKE_SERVICE_LOG="$tmp/logs/service.log"
export FAKE_BUSYBOX_LOG="$tmp/logs/busybox.log"
export FAKE_SOCAT_LOG="$tmp/logs/socat.log"

reset_logs() {
  : >"$FAKE_CTL_LOG"
  : >"$FAKE_IPTABLES_LOG"
  : >"$FAKE_IP_LOG"
  : >"$FAKE_GETENT_LOG"
  : >"$FAKE_CURL_LOG"
  : >"$FAKE_MICROSOCKS_LOG"
  : >"$FAKE_SERVICE_LOG"
  : >"$FAKE_BUSYBOX_LOG"
  : >"$FAKE_SOCAT_LOG"
  : >"$tmp/logs/local_http.jsonl"
  rm -f "$FAKE_IPTABLES_CHAIN_FILE" "${FAKE_IPTABLES_CHAIN_FILE}.rules" "$FAKE_IPTABLES_ATTACHED_FILE"
  rm -f "$tmp/tmp/expressvpn/reconnect-failure.flag"
  rm -f "$tmp/tmp/expressvpn-metrics.state"
  rmdir "$tmp/tmp/expressvpn-metrics.lock" 2>/dev/null || true
}

pass_count=0
xfail_count=0
fail_count=0

pass_case() {
  pass_count=$((pass_count + 1))
  printf 'ok - %s\n' "$1"
}

fail_case() {
  fail_count=$((fail_count + 1))
  printf 'not ok - %s\n' "$1"
  if [[ -n "${2:-}" ]]; then
    printf '  detail: %s\n' "$2"
  fi
}

# Run a desired-behavior check that is expected to fail on the current baseline (XFAIL).
# Arguments: <finding-id> <description> <evidence> <fn_name>
expect_defect() {
  local finding="$1" desc="$2" evidence="$3" fn="$4"
  set +e
  ( "$fn" ) >"$tmp/xfail.out" 2>&1
  local rc=$?
  set -e
  if [[ "$rc" -ne 0 ]]; then
    xfail_count=$((xfail_count + 1))
    printf 'xfail [%s] - %s (%s)\n' "$finding" "$desc" "$evidence"
  else
    fail_count=$((fail_count + 1))
    printf 'xpass [%s] - %s (expected defect did not reproduce; update baseline/assertion)\n' "$finding" "$desc"
  fi
}

assert_eq() {
  local actual="$1" expected="$2" msg="$3"
  if [[ "$actual" != "$expected" ]]; then
    echo "$msg: got '$actual', expected '$expected'" >&2
    return 1
  fi
}

assert_contains() {
  local haystack="$1" needle="$2" msg="$3"
  if ! grep -Fq -- "$needle" <<<"$haystack"; then
    echo "$msg: missing '$needle'" >&2
    return 1
  fi
}

assert_file_contains() {
  local file="$1" needle="$2" msg="$3"
  if ! grep -Fq -- "$needle" "$file"; then
    echo "$msg ($file): missing '$needle'" >&2
    return 1
  fi
}

# ==============================================================================
# Group A: uname.sh (Network Lock kernel version gate)
# ==============================================================================
reset_logs
FAKE_UNAME_R="6.1.0" NETWORK="on" bash "$repo_root/files/uname.sh" >"$tmp/out" 2>&1
if grep -Fxq "set networklock true" "$FAKE_CTL_LOG"; then
  pass_case "uname.sh enables networklock on kernel >= 4.9"
else
  fail_case "uname.sh enables networklock on kernel >= 4.9"
fi

reset_logs
FAKE_UNAME_R="4.4.180" NETWORK="on" bash "$repo_root/files/uname.sh" >"$tmp/out" 2>&1
if grep -Fxq "set networklock false" "$FAKE_CTL_LOG" && grep -Fq "lower than the minimum required" "$tmp/out"; then
  pass_case "uname.sh disables networklock on kernel < 4.9"
else
  fail_case "uname.sh disables networklock on kernel < 4.9"
fi

reset_logs
FAKE_UNAME_R="6.1.0" NETWORK="off" bash "$repo_root/files/uname.sh" >"$tmp/out" 2>&1
if grep -Fxq "set networklock false" "$FAKE_CTL_LOG"; then
  pass_case "uname.sh honors NETWORK=off"
else
  fail_case "uname.sh honors NETWORK=off"
fi

# ==============================================================================
# Group B: start.sh entrypoint, command override, LAN, DNS, SOCKS, supervision
# ==============================================================================
# Missing expressvpnctl exits 1.
reset_logs
set +e
PATH="/usr/bin:/bin" bash "$tmp/expressvpn/start.sh" >"$tmp/out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] && grep -Fq "expressvpnctl not found" "$tmp/out"; then
  pass_case "start.sh exits 1 when expressvpnctl is missing"
else
  fail_case "start.sh exits 1 when expressvpnctl is missing"
fi

# Missing CODE exits 1.
reset_logs
set +e
CODE="" bash "$tmp/expressvpn/start.sh" >"$tmp/out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] && grep -Fq "Activation code is required" "$tmp/out"; then
  pass_case "start.sh exits 1 when CODE is empty"
else
  fail_case "start.sh exits 1 when CODE is empty"
fi

# Invalid PROTOCOL exits 1.
reset_logs
set +e
CODE="test-code" PROTOCOL="wireguard-bogus" bash "$tmp/expressvpn/start.sh" >"$tmp/out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] && grep -Fq "Unsupported PROTOCOL value: wireguard-bogus" "$tmp/out"; then
  pass_case "start.sh rejects unsupported PROTOCOL"
else
  fail_case "start.sh rejects unsupported PROTOCOL"
fi

# Full startup happy path with command override, region -1 retry, LAN routes, DNS whitelist, SOCKS NONE normalization.
reset_logs
mkdir -p "$tmp/sys/class/net/tun0"
set +e
CODE="test-code" SERVER="usa new_york" PROTOCOL="LightwayUDP" ALLOW_LAN="true" \
  LAN_CIDR="192.168.55.0/24,10.20.0.0/16" WHITELIST_DNS="1.1.1.1,9.9.9.9" \
  SOCKS="on" SOCKS_USER="NONE" SOCKS_PASS="none" SOCKS_LOGS="false" \
  FAKE_CTL_CONNECT_FAIL_PATTERN="usa-new-york" \
  bash "$tmp/expressvpn/start.sh" bash -c 'for _ in $(seq 1 20); do [[ -s "'"$FAKE_MICROSOCKS_LOG"'" ]] && break; sleep 0.05; done; echo override-ran; exit 42' >"$tmp/out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 42 ]] \
  && grep -Fq "override-ran" "$tmp/out" \
  && grep -Fq "set protocol lightwayudp" "$FAKE_CTL_LOG" \
  && grep -Fq "connect usa-new-york-1" "$FAKE_CTL_LOG" \
  && grep -Fq "background enable" "$FAKE_CTL_LOG" \
  && grep -Fq "route replace 192.168.55.0/24 via 172.17.0.1 dev eth0" "$FAKE_IP_LOG" \
  && grep -Fq "route replace 10.20.0.0/16 via 172.17.0.1 dev eth0" "$FAKE_IP_LOG" \
  && grep -Fq -- "-A xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p udp -m udp --dport 53 -j ACCEPT" "$FAKE_IPTABLES_LOG" \
  && grep -Fq -- "-q -i 0.0.0.0 -p 1080" "$FAKE_MICROSOCKS_LOG"; then
  pass_case "start.sh executes startup flow, region -1 fallback, LAN/DNS rules, SOCKS NONE, and command override exit code"
else
  fail_case "start.sh startup flow and command override" "rc=$rc"
fi

# Already logged into account continues and enables background mode.
reset_logs
set +e
CODE="test-code" FAKE_CTL_LOGIN_EXIT=1 FAKE_CTL_LOGIN_OUT="Already logged into account" \
  bash "$tmp/expressvpn/start.sh" true >"$tmp/out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 0 ]] && grep -Fq "Already logged in; skipping activation." "$tmp/out" && grep -Fq "background enable" "$FAKE_CTL_LOG"; then
  pass_case "start.sh treats already-logged-in session as success"
else
  fail_case "start.sh treats already-logged-in session as success" "rc=$rc"
fi

# SOCKS mismatched credentials exit 1.
reset_logs
set +e
CODE="test-code" SOCKS="on" SOCKS_USER="alice" SOCKS_PASS="" \
  bash "$tmp/expressvpn/start.sh" true >"$tmp/out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] && grep -Fq "Both SOCKS_USER and SOCKS_PASS must be set, or neither." "$tmp/out"; then
  pass_case "start.sh rejects SOCKS_USER without SOCKS_PASS"
else
  fail_case "start.sh rejects SOCKS_USER without SOCKS_PASS" "rc=$rc"
fi

# F-02 fixed in E03 3.1: SOCKS_AUTH_ONCE/WHITELIST without credentials fail validation before launch.
reset_logs
set +e
CODE="test-code" SOCKS="on" SOCKS_AUTH_ONCE="true" SOCKS_USER="" SOCKS_PASS="" \
  bash "$tmp/expressvpn/start.sh" bash -c 'sleep 0.4' >"$tmp/f02.out" 2>&1
rc=$?
set -e
if [[ "$rc" -ne 0 ]] \
  && grep -Fq "SOCKS_AUTH_ONCE requires both SOCKS_USER and SOCKS_PASS" "$tmp/f02.out" \
  && [[ ! -s "$FAKE_MICROSOCKS_LOG" ]]; then
  pass_case "SOCKS_AUTH_ONCE without credentials fails validation before microsocks launch"
else
  fail_case "SOCKS_AUTH_ONCE without credentials fails validation before microsocks launch" "rc=$rc"
fi
set +e
CODE="test-code" SOCKS="on" SOCKS_WHITELIST="127.0.0.1" SOCKS_USER="" SOCKS_PASS="" \
  bash "$tmp/expressvpn/start.sh" bash -c 'sleep 0.4' >"$tmp/f02w.out" 2>&1
rc=$?
set -e
if [[ "$rc" -ne 0 ]] \
  && grep -Fq "SOCKS_WHITELIST requires both SOCKS_USER and SOCKS_PASS" "$tmp/f02w.out" \
  && [[ ! -s "$FAKE_MICROSOCKS_LOG" ]]; then
  pass_case "SOCKS_WHITELIST without credentials fails validation before microsocks launch"
else
  fail_case "SOCKS_WHITELIST without credentials fails validation before microsocks launch" "rc=$rc"
fi

# F-03 fixed in E03 3.2: SOCKS with user/pass passes -0 to scrub credentials from argv.
reset_logs
set +e
CODE="test-code" SOCKS="on" SOCKS_IP="127.0.0.1" SOCKS_PORT="19875" \
  SOCKS_USER="alice" SOCKS_PASS="s3cr3t" \
  bash "$tmp/expressvpn/start.sh" bash -c 'sleep 0.1' >"$tmp/f03.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 0 ]] \
  && grep -Fq -- "-0" "$FAKE_MICROSOCKS_LOG" \
  && ! grep -Fq "s3cr3t" "$tmp/f03.out"; then
  pass_case "microsocks launched with -0 and password absent from logs"
else
  fail_case "microsocks launched with -0 and password absent from logs" "rc=$rc args=$(cat "$FAKE_MICROSOCKS_LOG")"
fi

# F-10(b) fixed in E02 2.1: initial connect timeout fails startup before enabling Network Lock.
reset_logs
set +e
CODE="test-code" NETWORK="on" FAKE_CTL_CONNECTIONSTATE="Connecting" CONNECT_TIMEOUT="0.2" \
  bash "$tmp/expressvpn/start.sh" true >"$tmp/f10b.out" 2>&1
rc=$?
set -e
if [[ "$rc" -ne 0 ]] \
  && ! grep -Fxq "set networklock true" "$FAKE_CTL_LOG" \
  && grep -Fq "suppressing Network Lock" "$tmp/f10b.out" \
  && [[ -f "$tmp/tmp/expressvpn/reconnect-failure.flag" ]]; then
  pass_case "initial connect timeout fails startup, suppresses Network Lock, and flags unhealthy"
else
  fail_case "initial connect timeout fails startup, suppresses Network Lock, and flags unhealthy" "rc=$rc"
fi

# F-10(e) fixed in E02 2.2: DNS whitelist allows both UDP/53 and TCP/53 idempotently.
reset_logs
set +e
CODE="test-code" WHITELIST_DNS="1.1.1.1" bash "$tmp/expressvpn/start.sh" true >"$tmp/f10e.out" 2>&1
rc=$?
set -e
rules_file="${FAKE_IPTABLES_CHAIN_FILE}.rules"
if [[ "$rc" -eq 0 ]] \
  && grep -Fxq -- "xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p udp -m udp --dport 53 -j ACCEPT" "$rules_file" \
  && grep -Fxq -- "xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p tcp -m tcp --dport 53 -j ACCEPT" "$rules_file" \
  && [[ "$(grep -Fc -- "-p udp -m udp --dport 53" "$rules_file")" -eq 1 ]] \
  && [[ "$(grep -Fc -- "-p tcp -m tcp --dport 53" "$rules_file")" -eq 1 ]]; then
  pass_case "DNS whitelist allows TCP/53 in addition to UDP/53 without duplicates"
else
  fail_case "DNS whitelist allows TCP/53 in addition to UDP/53 without duplicates" "rc=$rc rules=$(cat "$rules_file" 2>/dev/null)"
fi

# Preserved supervision loop: reconnect attempts write failure flag after threshold, then clear on recovery.
reset_logs
rmdir "$tmp/sys/class/net/tun0" 2>/dev/null || true
printf 'Connected\n' > "$tmp/ctl_state"
cat >"$tmp/bin/expressvpnctl_sup" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_CTL_LOG:?}"
case "${1:-}" in --timeout) shift 2 ;; esac
case "${1:-}" in
  connect)
    if [[ -f "${FAKE_SUP_FAIL_FILE:?}" ]]; then
      exit 1
    fi
    printf 'Connected\n' > "${FAKE_CTL_STATE_FILE:?}"
    mkdir -p "${FAKE_SUP_TUN_DIR:?}"
    exit 0
    ;;
  get)
    [[ "${2:-}" == "connectionstate" ]] && cat "${FAKE_CTL_STATE_FILE:?}"
    ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$tmp/bin/expressvpnctl_sup"
rm -f "$tmp/sup_fail"
mkdir -p "$tmp/sup_bin"
cp "$tmp/bin/expressvpnctl_sup" "$tmp/sup_bin/expressvpnctl"
set +e
PATH="$tmp/sup_bin:$PATH" CODE="test-code" FAKE_CTL_STATE_FILE="$tmp/ctl_state" \
  FAKE_SUP_FAIL_FILE="$tmp/sup_fail" FAKE_SUP_TUN_DIR="$tmp/sys/class/net/tun0" \
  CONNECTION_CHECK_INTERVAL=1 RECONNECT_FAILURE_THRESHOLD=2 \
  bash "$tmp/expressvpn/start.sh" bash -c '
    sleep 0.3
    touch "'"$tmp/sup_fail"'"
    printf "Disconnected\n" > "'"$tmp/ctl_state"'"
    rmdir "'"$tmp/sys/class/net/tun0"'" 2>/dev/null || true
    flag="'"$tmp/tmp/expressvpn/reconnect-failure.flag"'"
    for _ in $(seq 1 50); do
      [[ -f "$flag" ]] && break
      sleep 0.1
    done
    [[ -f "$flag" ]] || exit 11
    rm -f "'"$tmp/sup_fail"'"
    for _ in $(seq 1 50); do
      [[ ! -f "$flag" ]] && exit 0
      sleep 0.1
    done
    exit 12
  ' >"$tmp/sup.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 0 ]]; then
  pass_case "supervise_connection_loop writes reconnect-failure.flag at threshold and clears on recovery"
else
  fail_case "supervise_connection_loop failure flag lifecycle" "rc=$rc"
fi

# F-10(c) fixed in E02 2.2: reconnect re-applies LAN_CIDR routes and DNS whitelist rules.
reset_logs
printf 'Connected\n' > "$tmp/ctl_state"
mkdir -p "$tmp/sys/class/net/tun0"
set +e
CODE="test-code" ALLOW_LAN="true" LAN_CIDR="192.168.55.0/24" WHITELIST_DNS="1.1.1.1" \
  FAKE_CTL_STATE_FILE="$tmp/ctl_state" CONNECTION_CHECK_INTERVAL=0.2 CONNECT_TIMEOUT=2.0 CONNECT_POLL_INTERVAL=0.05 \
  bash "$tmp/expressvpn/start.sh" bash -c '
    : > "'"$FAKE_IP_LOG"'"
    : > "'"$FAKE_IPTABLES_LOG"'"
    : > "'"$FAKE_CTL_LOG"'"
    printf "Disconnected\n" > "'"$tmp/ctl_state"'"
    for _ in $(seq 1 50); do
      grep -Fq "connect smart" "'"$FAKE_CTL_LOG"'" && break
      sleep 0.05
    done
    printf "Connected\n" > "'"$tmp/ctl_state"'"
    for _ in $(seq 1 60); do
      grep -Fq "route replace 192.168.55.0/24" "'"$FAKE_IP_LOG"'" && exit 0
      sleep 0.05
    done
    exit 13
  ' >"$tmp/f10c.out" 2>&1
rc=$?
set -e
rules_file="${FAKE_IPTABLES_CHAIN_FILE}.rules"
if [[ "$rc" -eq 0 ]] \
  && grep -Fq "route replace 192.168.55.0/24 via 172.17.0.1 dev eth0" "$FAKE_IP_LOG" \
  && grep -Fq -- "-C xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p udp -m udp --dport 53 -j ACCEPT" "$FAKE_IPTABLES_LOG" \
  && grep -Fq -- "-C xvpn_dns_ip_exceptions -d 1.1.1.1/32 -p tcp -m tcp --dport 53 -j ACCEPT" "$FAKE_IPTABLES_LOG" \
  && [[ "$(grep -Fc -- "-p udp -m udp --dport 53" "$rules_file")" -eq 1 ]] \
  && [[ "$(grep -Fc -- "-p tcp -m tcp --dport 53" "$rules_file")" -eq 1 ]]; then
  pass_case "supervision reconnect re-applies LAN_CIDR routes and DNS whitelist without duplicates"
else
  fail_case "supervision reconnect re-applies LAN_CIDR routes and DNS whitelist without duplicates" "rc=$rc ip=$(cat "$FAKE_IP_LOG")"
fi

# ==============================================================================
# Group C: Control Server API (files/control-server.sh)
# ==============================================================================
# Fixture TOML config with basic + apikey + restricted roles.
cat >"$tmp/config.toml" <<'EOF'
[[roles]]
name = "admin"
routes = ["*"]
auth = "basic"
username = "admin"
password = "test-password"

[[roles]]
name = "readonly"
routes = ["GET /v1/status", "GET /v1/health"]
auth = "apikey"
apikey = "test-api-key"
EOF

cat >"$tmp/expressvpn/dnsleaktest.sh" <<'EOF'
#!/usr/bin/env bash
if [[ "${FAKE_DNSLEAK_INVALID:-0}" == "1" ]]; then
  echo "NOT-JSON-FROM-UPSTREAM"
  exit 0
fi
if [[ "${FAKE_DNSLEAK_FAIL:-0}" == "1" ]]; then
  echo "dnsleak error" >&2
  exit 1
fi
printf '[{"type":"ip","ip":"198.51.100.42"},{"type":"dns","ip":"10.255.0.1"},{"type":"conclusion","ip":"DNS may not be leaking."}]\n'
EOF
chmod +x "$tmp/expressvpn/dnsleaktest.sh"

export AUTH_CONFIG="$tmp/config.toml"
python3 "$tmp/local_ctrl.py" "$tmp/expressvpn/control-server.sh" "$tmp/ctrl_port" &
local_ctrl_pid=$!
for _ in $(seq 1 50); do
  [[ -s "$tmp/ctrl_port" ]] && break
  sleep 0.05
done
CTRL_BASE="http://127.0.0.1:$(cat "$tmp/ctrl_port")"

http_call() {
  local method="$1" path="$2"
  shift 2
  local real_curl=/usr/bin/curl
  [[ -x /opt/homebrew/bin/curl ]] && real_curl=/opt/homebrew/bin/curl
  "$real_curl" -sS -w '\n%{http_code}' -X "$method" "${CTRL_BASE}${path}" "$@"
}

# Verify all 14 endpoints + 404 + auth over real TCP/HTTP using curl.
reset_logs
resp=$(http_call GET /v1/health -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.status == "ok" and (.timestamp | length > 0)' >/dev/null <<<"$body"; then
  pass_case "GET /v1/health returns 200 JSON over HTTP"
else
  fail_case "GET /v1/health" "code=$code body=$body"
fi

resp=$(http_call GET /v1/status -H "X-API-Key: test-api-key")
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.connected == true and .server == "germany-frankfurt-1" and .ip == "10.8.0.2"' >/dev/null <<<"$body"; then
  pass_case "GET /v1/status returns 200 JSON with X-API-Key"
else
  fail_case "GET /v1/status" "code=$code body=$body"
fi

resp=$(http_call GET /v1/vpn/status -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.status == "running"' >/dev/null <<<"$body"; then
  pass_case "GET /v1/vpn/status returns running when Connected"
else
  fail_case "GET /v1/vpn/status" "code=$code body=$body"
fi

resp=$(http_call GET /v1/vpn/settings -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.protocol == "lightwayudp" and .region == "germany-frankfurt-1" and .allow_lan == "true"' >/dev/null <<<"$body"; then
  pass_case "GET /v1/vpn/settings returns protocol/region/allow_lan"
else
  fail_case "GET /v1/vpn/settings" "code=$code body=$body"
fi

resp=$(http_call POST /v1/vpn/settings -u admin:test-password -d '{"protocol":"wireguard","region":"usa new york","allow_lan":false}')
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.success == true and (.applied | index("protocol")) != null and .region == "usa-new-york"' >/dev/null <<<"$body"; then
  pass_case "POST /v1/vpn/settings updates settings and returns 200"
else
  fail_case "POST /v1/vpn/settings" "code=$code body=$body"
fi

# F-05 / handler error status: POST /v1/vpn/settings invalid protocol returns 400 Bad Request JSON.
resp=$(http_call POST /v1/vpn/settings -u admin:test-password -d '{"protocol":"bogus"}')
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "400" ]] && jq -e '.success == false and (.error | contains("Unsupported protocol"))' >/dev/null <<<"$body"; then
  pass_case "POST /v1/vpn/settings invalid protocol returns 400 JSON error"
else
  fail_case "POST /v1/vpn/settings invalid protocol" "code=$code body=$body"
fi

resp=$(http_call GET /v1/servers -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e 'length == 3 and .[0] == "smart"' >/dev/null <<<"$body"; then
  pass_case "GET /v1/servers returns JSON array of regions"
else
  fail_case "GET /v1/servers" "code=$code body=$body"
fi

resp=$(http_call GET /v1/ip -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.ip == "198.51.100.42" and .country == ""' >/dev/null <<<"$body"; then
  pass_case "GET /v1/ip returns public IP JSON via fallback endpoint"
else
  fail_case "GET /v1/ip" "code=$code body=$body"
fi

resp=$(http_call GET /v1/publicip/ip -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.public_ip == "198.51.100.42"' >/dev/null <<<"$body"; then
  pass_case "GET /v1/publicip/ip returns public_ip JSON"
else
  fail_case "GET /v1/publicip/ip" "code=$code body=$body"
fi

resp=$(http_call GET /v1/dns -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.dns_servers == ["10.255.0.1","1.1.1.1"]' >/dev/null <<<"$body"; then
  pass_case "GET /v1/dns returns parsed resolv.conf nameservers"
else
  fail_case "GET /v1/dns" "code=$code body=$body"
fi

resp=$(http_call GET /v1/dns/status -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.status == "running"' >/dev/null <<<"$body"; then
  pass_case "GET /v1/dns/status returns running"
else
  fail_case "GET /v1/dns/status" "code=$code body=$body"
fi

resp=$(http_call GET /v1/dnsleak -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.dns_servers_found == ["10.255.0.1"] and .conclusion == "DNS may not be leaking."' >/dev/null <<<"$body"; then
  pass_case "GET /v1/dnsleak returns parsed DNS leak JSON"
else
  fail_case "GET /v1/dnsleak" "code=$code body=$body"
fi

resp=$(http_call GET /v1/speedtest -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.download_mbps == 250.5' >/dev/null <<<"$body"; then
  pass_case "GET /v1/speedtest returns speedtest JSON without Saved footer"
else
  fail_case "GET /v1/speedtest" "code=$code body=$body"
fi

resp=$(http_call POST /v1/connect -u admin:test-password -d '{"server":"usa new york"}')
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.success == true and .server == "usa-new-york"' >/dev/null <<<"$body"; then
  pass_case "POST /v1/connect connects and returns resolved server JSON"
else
  fail_case "POST /v1/connect" "code=$code body=$body"
fi

resp=$(http_call POST /v1/disconnect -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "200" ]] && jq -e '.success == true' >/dev/null <<<"$body"; then
  pass_case "POST /v1/disconnect returns success JSON"
else
  fail_case "POST /v1/disconnect" "code=$code body=$body"
fi

resp=$(http_call GET /v1/nonexistent -u admin:test-password)
code=$(tail -n1 <<<"$resp"); body=$(sed '$d' <<<"$resp")
if [[ "$code" == "404" ]] && jq -e '.error == "Endpoint not found"' >/dev/null <<<"$body"; then
  pass_case "unknown route returns 404 JSON"
else
  fail_case "unknown route returns 404 JSON" "code=$code body=$body"
fi

# Auth enforcement: 401 without creds, 403 for disallowed route, Bearer support, 500 on invalid TOML.
resp=$(http_call GET /v1/status)
code=$(tail -n1 <<<"$resp")
if [[ "$code" == "401" ]]; then
  pass_case "configured auth rejects unauthenticated request with 401"
else
  fail_case "configured auth rejects unauthenticated request" "code=$code"
fi

# Route allowlist returns 403 when no configured role permits the requested route.
cat >"$tmp/readonly.toml" <<'EOF'
[[roles]]
name = "readonly"
routes = ["GET /v1/status", "GET /v1/health"]
auth = "apikey"
apikey = "test-api-key"
EOF
resp=$(printf 'POST /v1/disconnect HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer test-api-key\r\n\r\n' | \
  AUTH_CONFIG="$tmp/readonly.toml" bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
if grep -Fq "403 Forbidden" <<<"$resp" && grep -Fq "Route not permitted" <<<"$resp"; then
  pass_case "route allowlist rejects disallowed route with 403"
else
  fail_case "route allowlist rejects disallowed route" "$resp"
fi

# Direct --handle tests for malformed TOML & env auth fallback.
printf '[[roles]\nbad = toml\n' > "$tmp/bad.toml"
resp=$(printf 'GET /v1/health HTTP/1.1\r\nHost: localhost\r\n\r\n' | AUTH_CONFIG="$tmp/bad.toml" bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
if grep -Fq "500 Internal Server Error" <<<"$resp" && grep -Fq "Authentication configuration invalid" <<<"$resp"; then
  pass_case "malformed AUTH_CONFIG TOML fails closed with 500"
else
  fail_case "malformed AUTH_CONFIG TOML fails closed with 500"
fi

# F-01 fixed in E04 4.2: missing AUTH_CONFIG with no env role fails closed with 500 config error.
f01_out=$(printf 'GET /v1/health HTTP/1.1\r\nHost: localhost\r\n\r\n' | \
  env -u CONTROL_AUTH_TYPE AUTH_CONFIG="$tmp/does-not-exist.toml" bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
if grep -Fq "HTTP/1.1 500 Internal Server Error" <<<"$f01_out" \
  && grep -Fq "Authentication configuration missing" <<<"$f01_out" \
  && ! grep -Fq "200 OK" <<<"$f01_out"; then
  pass_case "missing AUTH_CONFIG and no env role fails closed with 500 JSON error"
else
  fail_case "missing AUTH_CONFIG and no env role fails closed with 500 JSON error" "$f01_out"
fi

f01_none_default_out=$(printf 'GET /v1/health HTTP/1.1\r\nHost: localhost\r\n\r\n' | \
  env -u CONTROL_AUTH_USER -u CONTROL_AUTH_PASSWORD -u CONTROL_API_KEY -u CONTROL_AUTH_ROUTES \
  CONTROL_AUTH_TYPE=none AUTH_CONFIG="$tmp/does-not-exist.toml" \
  bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
if grep -Fq "HTTP/1.1 403 Forbidden" <<<"$f01_none_default_out"; then
  pass_case "CONTROL_AUTH_TYPE=none without CONTROL_AUTH_ROUTES fails closed with 403"
else
  fail_case "CONTROL_AUTH_TYPE=none without CONTROL_AUTH_ROUTES fails closed with 403" "$f01_none_default_out"
fi

f01_none_out=$(printf 'GET /v1/health HTTP/1.1\r\nHost: localhost\r\n\r\n' | \
  env -u CONTROL_AUTH_USER -u CONTROL_AUTH_PASSWORD -u CONTROL_API_KEY \
  CONTROL_AUTH_TYPE=none CONTROL_AUTH_ROUTES='*' AUTH_CONFIG="$tmp/does-not-exist.toml" \
  bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
if grep -Fq "HTTP/1.1 200 OK" <<<"$f01_none_out"; then
  pass_case "explicit CONTROL_AUTH_TYPE=none with CONTROL_AUTH_ROUTES=* allows anonymous access"
else
  fail_case "explicit CONTROL_AUTH_TYPE=none with CONTROL_AUTH_ROUTES=* allows anonymous access" "$f01_none_out"
fi

# F-07 fixed in E04 4.2: empty roles = [] TOML fails closed as 500 config error.
printf 'roles = []\n' > "$tmp/empty_roles.toml"
f07_out=$(printf 'GET /v1/health HTTP/1.1\r\nHost: localhost\r\n\r\n' | \
  AUTH_CONFIG="$tmp/empty_roles.toml" bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
if grep -Fq "HTTP/1.1 500 Internal Server Error" <<<"$f07_out" \
  && grep -Fq "Authentication configuration invalid" <<<"$f07_out" \
  && ! grep -Fq "WWW-Authenticate" <<<"$f07_out"; then
  pass_case "TOML roles = [] fails closed with 500 config error instead of blank Basic auth role"
else
  fail_case "TOML roles = [] fails closed with 500 config error instead of blank Basic auth role" "$f07_out"
fi

# F-04 fixed in E04 4.1: malformed Content-Length returns 400 JSON without crashing.
set +e
f04_out=$(printf 'POST /v1/connect HTTP/1.1\r\nHost: localhost\r\nAuthorization: Basic YWRtaW46dGVzdC1wYXNzd29yZA==\r\nContent-Length: abc\r\n\r\n' | \
  AUTH_CONFIG="$tmp/config.toml" bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
set -e
if grep -Fq "HTTP/1.1 400 Bad Request" <<<"$f04_out" \
  && grep -Fq '"error"' <<<"$f04_out" \
  && grep -Fq "Content-Type: application/json" <<<"$f04_out"; then
  pass_case "malformed Content-Length returns 400 JSON error without crashing handler"
else
  fail_case "malformed Content-Length returns 400 JSON error without crashing handler" "$f04_out"
fi

# F-05 fixed in E04 4.1: invalid dnsleaktest.sh JSON returns 502 JSON error instead of empty 200.
set +e
f05_out=$(printf 'GET /v1/dnsleak HTTP/1.1\r\nHost: localhost\r\nAuthorization: Basic YWRtaW46dGVzdC1wYXNzd29yZA==\r\n\r\n' | \
  FAKE_DNSLEAK_INVALID=1 AUTH_CONFIG="$tmp/config.toml" bash "$tmp/expressvpn/control-server.sh" --handle 2>/dev/null)
set -e
if grep -Fq "HTTP/1.1 502 Bad Gateway" <<<"$f05_out" \
  && grep -Fq '"error"' <<<"$f05_out" \
  && ! grep -Fq "Content-Length: 0" <<<"$f05_out"; then
  pass_case "invalid dnsleaktest.sh JSON returns 502 JSON error instead of empty 200 OK"
else
  fail_case "invalid dnsleaktest.sh JSON returns 502 JSON error instead of empty 200 OK" "$f05_out"
fi

# ==============================================================================
# Group D: Prometheus metrics (files/metrics.cgi, files/metrics-server.sh, start.sh)
# ==============================================================================
reset_logs
mkdir -p "$tmp/sys/class/net/tun0/statistics"
printf '1000\n' > "$tmp/sys/class/net/tun0/statistics/rx_bytes"
printf '500\n' > "$tmp/sys/class/net/tun0/statistics/tx_bytes"
printf '10\n' > "$tmp/sys/class/net/tun0/statistics/rx_packets"
printf '5\n' > "$tmp/sys/class/net/tun0/statistics/tx_packets"
printf '0\n' > "$tmp/sys/class/net/tun0/statistics/rx_errors"
printf '0\n' > "$tmp/sys/class/net/tun0/statistics/tx_errors"
printf '0\n' > "$tmp/sys/class/net/tun0/statistics/rx_dropped"
printf '0\n' > "$tmp/sys/class/net/tun0/statistics/tx_dropped"
printf '1500\n' > "$tmp/sys/class/net/tun0/mtu"
printf 'unknown\n' > "$tmp/sys/class/net/tun0/operstate"

metrics_out=$(bash "$tmp/expressvpn/metrics.cgi")
if grep -Fq 'Content-Type: text/plain; version=0.0.4' <<<"$metrics_out" \
  && grep -Fq 'expressvpn_connection_status 1' <<<"$metrics_out" \
  && grep -Fq 'expressvpn_connection_state{state="Connected"} 1' <<<"$metrics_out" \
  && grep -Fq 'expressvpn_network_rx_bytes_total{interface="tun0"} 1000' <<<"$metrics_out" \
  && grep -Fq '# TYPE expressvpn_network_rx_bytes_total counter' <<<"$metrics_out" \
  && grep -Fq '# TYPE expressvpn_connection_status gauge' <<<"$metrics_out" \
  && ! grep -Fq 'per_second' <<<"$metrics_out" \
  && grep -Fq 'expressvpn_vpn_interface_up{interface="tun0"} 0' <<<"$metrics_out"; then
  pass_case "metrics.cgi emits Prometheus metrics with HELP/TYPE metadata, raw counters, and current operstate=unknown -> 0 behavior"
else
  fail_case "metrics.cgi output check"
fi

# F-11 (fixed): fallback metrics-server.sh can execute metrics.cgi without manual chmod +x.
check_f11_metrics_fallback_exec_perm() {
  local out
  out=$(printf 'GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n' | METRICS_EXPECTED_PATH="/custom.cgi" bash "$tmp/expressvpn/metrics-server.sh")
  grep -Fq '200 OK' <<<"$out"
}
if check_f11_metrics_fallback_exec_perm; then
  pass_case "metrics-server.sh fallback executes metrics.cgi without manual chmod +x"
else
  fail_case "metrics-server.sh fallback executes metrics.cgi without manual chmod +x"
fi

# With +x on staged metrics.cgi, verify metrics-server.sh HTTP routing and CGI header stripping.
chmod +x "$tmp/expressvpn/metrics.cgi"
srv_get=$(printf 'GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n' | METRICS_EXPECTED_PATH="/custom.cgi" bash "$tmp/expressvpn/metrics-server.sh")
srv_post=$(printf 'POST /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n' | METRICS_EXPECTED_PATH="/custom.cgi" bash "$tmp/expressvpn/metrics-server.sh")
srv_404=$(printf 'GET /nope HTTP/1.1\r\nHost: localhost\r\n\r\n' | METRICS_EXPECTED_PATH="/custom.cgi" bash "$tmp/expressvpn/metrics-server.sh")
srv_body=$(printf '%s' "$srv_get" | awk 'BEGIN{body=0} /^\r?$/{body=1; next} body{print}')
if grep -Fq '200 OK' <<<"$srv_get" \
  && grep -Fq 'expressvpn_connection_status 1' <<<"$srv_body" \
  && ! grep -Fq 'Content-Type:' <<<"$srv_body" \
  && grep -Fq '405 Method Not Allowed' <<<"$srv_post" \
  && grep -Fq '404 Not Found' <<<"$srv_404"; then
  pass_case "metrics-server.sh serves /metrics (stripping CGI header), 405 on POST, 404 on unknown path"
else
  fail_case "metrics-server.sh HTTP behavior"
fi

# start.sh rejects METRICS_PATH not ending in .cgi.
reset_logs
set +e
CODE="test-code" METRICS_PROMETHEUS="on" METRICS_PATH="/metrics" bash "$tmp/expressvpn/start.sh" true >"$tmp/mpath.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] && grep -Fq "METRICS_PATH must end with .cgi" "$tmp/mpath.out"; then
  pass_case "start.sh rejects METRICS_PATH without .cgi suffix"
else
  fail_case "start.sh rejects METRICS_PATH without .cgi suffix" "rc=$rc"
fi

# F-06 (fixed): Stale metrics lock is recovered so state updates persist.
check_f06_stale_metrics_lock_recovery() {
  reset_logs
  mkdir -p "$tmp/tmp/expressvpn-metrics.lock"
  local out
  out=$(FAKE_CTL_CONNECTIONSTATE="Connected" bash "$tmp/expressvpn/metrics.cgi")
  grep -Fq 'expressvpn_state_changes_total 1' <<<"$out" && [[ -f "$tmp/tmp/expressvpn-metrics.state" ]]
}
if check_f06_stale_metrics_lock_recovery; then
  pass_case "metrics.cgi recovers stale lock and persists state file"
else
  fail_case "metrics.cgi recovers stale lock and persists state file"
fi

# ==============================================================================
# Group E: Healthcheck (files/healthcheck.sh)
# ==============================================================================
# Failure flag -> /fail + exit 1.
reset_logs
touch "$tmp/tmp/expressvpn/reconnect-failure.flag"
set +e
HEALTHCHECK="hc-uuid-1" bash "$tmp/expressvpn/healthcheck.sh" >"$tmp/hc.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] \
  && grep -Fq "https://hc-ping.com/hc-uuid-1/fail" "$FAKE_CURL_LOG" \
  && grep -Fq '"/hc/hc-uuid-1/fail"' "$tmp/logs/local_http.jsonl"; then
  pass_case "healthcheck.sh fails and notifies /fail when reconnect-failure.flag exists"
else
  fail_case "healthcheck.sh failure flag" "rc=$rc"
fi

# Neither DDNS nor IP -> exit 0 with no network calls.
reset_logs
set +e
env -u DDNS -u IP -u HEALTHCHECK bash "$tmp/expressvpn/healthcheck.sh" >"$tmp/hc.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 0 ]] && [[ ! -s "$FAKE_CURL_LOG" ]] && [[ ! -s "$FAKE_GETENT_LOG" ]]; then
  pass_case "healthcheck.sh returns 0 with no target configured"
else
  fail_case "healthcheck.sh no target" "rc=$rc"
fi

# Empty/unresolved DDNS -> /fail + exit 1.
reset_logs
set +e
DDNS="" HEALTHCHECK="hc-uuid-2" bash "$tmp/expressvpn/healthcheck.sh" >"$tmp/hc.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] \
  && grep -Fq "https://hc-ping.com/hc-uuid-2/fail" "$FAKE_CURL_LOG" \
  && grep -Fq '"/hc/hc-uuid-2/fail"' "$tmp/logs/local_http.jsonl"; then
  pass_case "healthcheck.sh fails and notifies /fail when DDNS is empty"
else
  fail_case "healthcheck.sh empty DDNS" "rc=$rc"
fi

# IP leak match -> report-only: /fail, exit 1, no expressvpnctl or desired-state writes.
reset_logs
rm -f "$tmp/tmp/expressvpn/desired-state.json"
set +e
env -u DDNS IP="198.51.100.42" LOCAL_IPINFO_IP="198.51.100.42" SERVER="smart" HEALTHCHECK="hc-uuid-3" \
  DESIRED_STATE_FILE="$tmp/tmp/expressvpn/desired-state.json" \
  bash "$tmp/expressvpn/healthcheck.sh" >"$tmp/hc.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 1 ]] \
  && grep -Fq "https://hc-ping.com/hc-uuid-3/fail" "$FAKE_CURL_LOG" \
  && grep -Fq '"/hc/hc-uuid-3/fail"' "$tmp/logs/local_http.jsonl" \
  && [[ ! -s "$FAKE_CTL_LOG" ]] \
  && [[ ! -e "$tmp/tmp/expressvpn/desired-state.json" ]]; then
  pass_case "healthcheck.sh detects IP leak, notifies /fail, and exits 1 without mutating VPN state"
else
  fail_case "healthcheck.sh IP leak match" "rc=$rc"
fi

# DDNS mismatch (VPN active) -> healthy notification + exit 0.
reset_logs
set +e
DDNS="home.example.invalid" FAKE_GETENT_V4="203.0.113.10" LOCAL_IPINFO_IP="198.51.100.42" \
  HEALTHCHECK="hc-uuid-4" BEARER="tok-123" \
  bash "$tmp/expressvpn/healthcheck.sh" >"$tmp/hc.out" 2>&1
rc=$?
set -e
if [[ "$rc" -eq 0 ]] \
  && grep -Fq "https://hc-ping.com/hc-uuid-4" "$FAKE_CURL_LOG" \
  && ! grep -Fq "/fail" "$FAKE_CURL_LOG" \
  && grep -Fq '"authorization": "Bearer tok-123"' "$tmp/logs/local_http.jsonl"; then
  pass_case "healthcheck.sh succeeds and notifies hc-ping when DDNS differs from VPN IP"
else
  fail_case "healthcheck.sh DDNS healthy path" "rc=$rc"
fi

# F-08: When BEARER is unset/empty, healthcheck.sh omits Authorization header.
reset_logs
set +e
env -u DDNS -u BEARER IP="203.0.113.10" LOCAL_IPINFO_IP="198.51.100.42" \
  bash "$tmp/expressvpn/healthcheck.sh" >"$tmp/f08_unset.out" 2>&1
rc_unset=$?
set -e
if [[ "$rc_unset" -eq 0 ]] \
  && ! grep -Fq 'Authorization' "$FAKE_CURL_LOG" \
  && grep -Fq '"authorization": null' "$tmp/logs/local_http.jsonl"; then
  pass_case "healthcheck.sh omits Authorization header when BEARER is unset"
else
  fail_case "healthcheck.sh omits Authorization header when BEARER is unset" "rc=$rc_unset"
fi

reset_logs
set +e
env -u DDNS BEARER="" IP="203.0.113.10" LOCAL_IPINFO_IP="198.51.100.42" \
  bash "$tmp/expressvpn/healthcheck.sh" >"$tmp/f08_empty.out" 2>&1
rc_empty=$?
set -e
if [[ "$rc_empty" -eq 0 ]] \
  && ! grep -Fq 'Authorization' "$FAKE_CURL_LOG" \
  && grep -Fq '"authorization": null' "$tmp/logs/local_http.jsonl"; then
  pass_case "healthcheck.sh omits Authorization header when BEARER is empty"
else
  fail_case "healthcheck.sh omits Authorization header when BEARER is empty" "rc=$rc_empty"
fi

# ==============================================================================
# Summary
# ==============================================================================
printf '\nSummary: %d passed, %d expected defects (XFAIL), %d unexpected failures, 0 skipped\n' \
  "$pass_count" "$xfail_count" "$fail_count"

if [[ "$fail_count" -ne 0 ]]; then
  exit 1
fi
