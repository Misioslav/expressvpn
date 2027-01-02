#!/bin/bash
set -euo pipefail

# ExpressVPN Control Server
# HTTP API for controlling ExpressVPN container

CONTROL_PORT="${CONTROL_PORT:-8000}"
CONTROL_IP="${CONTROL_IP:-0.0.0.0}"
AUTH_CONFIG="${AUTH_CONFIG:-/expressvpn/config.toml}"
DESIRED_STATE_FILE="${DESIRED_STATE_FILE:-$(dirname "/tmp/expressvpn/reconnect-failure.flag")/desired-state.json}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HTTP_REQUEST_PARSER="${SCRIPT_DIR}/http_request_parser.py"

declare -a ROLE_NAMES=()
declare -a ROLE_AUTH_TYPES=()
declare -a ROLE_USERS=()
declare -a ROLE_PASSWORDS=()
declare -a ROLE_KEYS=()
declare -a ROLE_ROUTES=()
ROLE_COUNT=0
AUTH_CONFIG_ERROR=""

AUTH_FAILURE_STATUS="401 Unauthorized"
AUTH_FAILURE_HEADER=""
AUTH_FAILURE_MESSAGE="Authentication required"

positive_int_or_default() {
    local value="${1:-}" fallback="$2"
    if [[ "$value" =~ ^[1-9][0-9]*$ ]]; then
        printf '%s' "$value"
    else
        printf '%s' "$fallback"
    fi
}

MAX_REQUEST_LINE_BYTES=$(positive_int_or_default "${CONTROL_MAX_REQUEST_LINE_BYTES:-}" 8192)
MAX_HEADER_BYTES=$(positive_int_or_default "${CONTROL_MAX_HEADER_BYTES:-}" 32768)
MAX_HEADER_COUNT=$(positive_int_or_default "${CONTROL_MAX_HEADER_COUNT:-}" 100)
MAX_BODY_BYTES=$(positive_int_or_default "${CONTROL_MAX_BODY_BYTES:-}" 65536)

UPDATE_STATUS_CODE="200 OK"
UPDATE_BODY=""
DNS_LEAK_STATUS_CODE="200 OK"
DNS_LEAK_BODY=""
SPEEDTEST_STATUS_CODE="200 OK"
SPEEDTEST_BODY=""
CONNECT_STATUS_CODE="200 OK"
CONNECT_BODY=""
DISCONNECT_STATUS_CODE="200 OK"
DISCONNECT_BODY=""
SET_STATUS_CODE="200 OK"
SET_STATUS_BODY=""

log() {
    echo "[control-server] $*" >&2
}

write_desired_state() {
    local connected="$1"
    local target="$2"
    local protocol="$3"
    python3 - "$DESIRED_STATE_FILE" "$connected" "$target" "$protocol" <<'PY' || log "Failed to update desired state at $DESIRED_STATE_FILE"
import fcntl, json, os, sys, tempfile, time
from pathlib import Path

path = Path(sys.argv[1])
connected_raw, target_raw, protocol_raw = sys.argv[2:5]
path.parent.mkdir(parents=True, exist_ok=True)
lock_path = path.with_name(f".{path.name}.lock")
with open(lock_path, "a+", encoding="utf-8") as lock_fh:
    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
    state = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}
    if connected_raw in ("true", "false"):
        state["desired_connected"] = connected_raw == "true"
    if target_raw:
        state["target"] = target_raw
    if protocol_raw:
        state["protocol"] = protocol_raw.lower()
    state["updated_at"] = round(time.time(), 3)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True)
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
    finally:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
PY
}


http_response() {
    local status_code="$1"
    local content_type="${2:-application/json}"
    local body="${3:-}"
    local extra_headers="${4:-}"
    local body_length

    body_length=$(printf '%s' "$body" | LC_ALL=C wc -c | tr -d ' ')

    printf 'HTTP/1.1 %s\r\n' "$status_code"
    printf 'Content-Type: %s\r\n' "$content_type"
    printf 'Content-Length: %s\r\n' "$body_length"
    printf 'Connection: close\r\n'
    if [[ -n "$extra_headers" ]]; then
        printf '%s\r\n' "$extra_headers"
    fi
    printf '\r\n%s' "$body"
}

byte_length() {
    printf '%s' "$1" | LC_ALL=C wc -c | tr -d ' '
}

json_error_response() {
    local status_code="$1"
    local message="$2"
    local body
    body=$(jq -n --arg error "$message" '{error: $error}' 2>/dev/null || printf '{"error":"%s"}' "$message")
    http_response "$status_code" "application/json" "$body"
}

is_json_object() {
    local body="$1"
    [[ -n "$body" ]] || return 1
    printf '%s' "$body" | jq -e 'type == "object"' >/dev/null 2>&1
}

uppercase() {
    printf '%s' "$1" | tr '[:lower:]' '[:upper:]'
}

trim() {
    if [[ $# -gt 0 ]]; then
        printf '%s' "$1"
    else
        cat
    fi | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'
}

region_candidates() {
    local region="$1"
    local normalized

    normalized=$(printf '%s' "$region" | trim | tr '[:upper:] _' '[:lower:]--' | sed 's/--*/-/g;s/^-//;s/-$//')
    [[ -z "$normalized" ]] && normalized="smart"

    printf '%s\n' "$normalized"
    if [[ "$normalized" != "smart" && ! "$normalized" =~ -[0-9]+$ ]]; then
        printf '%s-1\n' "$normalized"
    fi
}

set_region() {
    local region="$1"
    local candidate

    while IFS= read -r candidate; do
        if expressvpnctl set region "$candidate" >/dev/null 2>&1; then
            printf '%s' "$candidate"
            return 0
        fi
    done < <(region_candidates "$region")

    return 1
}

load_auth_config() {
    ROLE_NAMES=()
    ROLE_AUTH_TYPES=()
    ROLE_USERS=()
    ROLE_PASSWORDS=()
    ROLE_KEYS=()
    ROLE_ROUTES=()
    ROLE_COUNT=0

    AUTH_CONFIG_ERROR=""

    if [[ ! -f "$AUTH_CONFIG" ]]; then
        local env_auth_raw="${CONTROL_AUTH_TYPE:-}"
        if [[ -z "$env_auth_raw" ]]; then
            log "Authentication configuration missing at $AUTH_CONFIG and CONTROL_AUTH_TYPE is not set"
            AUTH_CONFIG_ERROR="missing"
            return 0
        fi

        local env_auth="${env_auth_raw,,}"
        local env_user="${CONTROL_AUTH_USER:-}"
        local env_pass="${CONTROL_AUTH_PASSWORD:-}"
        local env_key="${CONTROL_API_KEY:-}"
        case "$env_auth" in
            basic)
                if [[ -z "$env_user" || -z "$env_pass" ]]; then
                    log "Invalid env auth configuration: basic requires CONTROL_AUTH_USER and CONTROL_AUTH_PASSWORD"
                    AUTH_CONFIG_ERROR="env"
                    return 0
                fi
                ;;
            api_key|apikey)
                env_auth="api_key"
                if [[ -z "$env_key" ]]; then
                    log "Invalid env auth configuration: api_key requires CONTROL_API_KEY"
                    AUTH_CONFIG_ERROR="env"
                    return 0
                fi
                ;;
            none)
                ;;
            *)
                log "Invalid env auth configuration: unsupported CONTROL_AUTH_TYPE"
                AUTH_CONFIG_ERROR="env"
                return 0
                ;;
        esac

        local role_name="${CONTROL_AUTH_NAME:-env-role}"
        local routes_input="${CONTROL_AUTH_ROUTES:-}"
        local formatted_routes=""
        if [[ -n "$routes_input" ]]; then
            local -a route_parts=()
            IFS=',' read -ra route_parts <<< "$routes_input"
            if (( ${#route_parts[@]} > 0 )); then
                for route in "${route_parts[@]}"; do
                    route="${route#${route%%[![:space:]]*}}"
                    route="${route%${route##*[![:space:]]}}"
                    [[ -z "$route" ]] && continue
                    if [[ -n "$formatted_routes" ]]; then
                        formatted_routes+=$'\n'
                    fi
                    formatted_routes+="$route"
                done
            fi
        fi
        if [[ -z "$formatted_routes" ]]; then
            log "Env role ${role_name} has no routes configured; denying all routes (set CONTROL_AUTH_ROUTES=\"*\" for unrestricted access)"
        fi

        ROLE_NAMES+=("$role_name")
        ROLE_AUTH_TYPES+=("$env_auth")
        ROLE_USERS+=("$env_user")
        ROLE_PASSWORDS+=("$env_pass")
        ROLE_KEYS+=("$env_key")
        ROLE_ROUTES+=("$formatted_routes")
        ROLE_COUNT=1
        return 0
    fi

    local parse_output
    if ! parse_output=$(python3 - "$AUTH_CONFIG" <<'PY'
import sys
try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - fallback for Debian bullseye
    import tomli as tomllib


def fail(message):
    print("ERROR\t" + message)
    raise SystemExit(1)


path = sys.argv[1]
try:
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
except Exception as exc:
    fail(f"invalid TOML: {exc}")

if not isinstance(data, dict):
    fail("configuration root must be a table")
roles = data.get("roles")
if not isinstance(roles, list) or not roles:
    fail("roles must be a non-empty list")

lines = []
for index, role in enumerate(roles, start=1):
    if not isinstance(role, dict):
        fail(f"role #{index} must be a table")
    name = role.get("name", "")
    if name is None:
        name = ""
    if not isinstance(name, str):
        fail(f"role #{index}: name must be a string")
    label = name or f"#{index}"

    auth_raw = role.get("auth", "")
    if auth_raw is None:
        auth_raw = ""
    if not isinstance(auth_raw, str):
        fail(f"role {label}: auth must be a string")
    auth = auth_raw.strip().lower()
    if auth in ("api_key", "apikey"):
        auth = "api_key"
    elif auth not in ("basic", "none"):
        fail(f"role {label}: unsupported auth type")

    username = role.get("username", "")
    password = role.get("password", "")
    api_key = role.get("api_key", "")
    if api_key is None or api_key == "":
        api_key = role.get("apikey", "")
    for field_name, value in (("username", username), ("password", password), ("api_key", api_key)):
        if value is not None and not isinstance(value, str):
            fail(f"role {label}: {field_name} must be a string")
    username = username or ""
    password = password or ""
    api_key = api_key or ""

    if auth == "basic" and (not username or not password):
        fail(f"role {label}: basic auth requires username and password")
    if auth == "api_key" and not api_key:
        fail(f"role {label}: api_key auth requires api_key")

    routes = role.get("routes")
    if routes is None:
        routes = []
    if not isinstance(routes, list) or any(not isinstance(route, str) for route in routes):
        fail(f"role {label}: routes must be a list of strings")
    if not any(route.strip() for route in routes):
        print(
            f"[control-server] Role {label} has no routes configured; denying all routes "
            '(set routes = ["*"] for unrestricted access)',
            file=sys.stderr,
        )

    for field in (name, auth, username, password, api_key, *routes):
        if any(ch in field for ch in ("\x1e", "\x1f", "\n", "\r")):
            fail(f"role {label}: field contains an unsupported control character")
    lines.append("\x1e".join([name, auth, username, password, api_key, "\x1f".join(routes)]))

print("\n".join(lines))
PY
    ); then
        local err_detail="${parse_output%%$'\n'*}"
        err_detail="${err_detail#ERROR$'\t'}"
        log "Failed to parse auth configuration at $AUTH_CONFIG${err_detail:+: $err_detail}"
        ROLE_COUNT=0
        AUTH_CONFIG_ERROR="parse"
        return 0
    fi

    while IFS=$'\x1e' read -r name auth username password api_key routes_line; do
        [[ -z "$name$auth$username$password$api_key$routes_line" ]] && continue
        ROLE_NAMES+=("$name")
        ROLE_AUTH_TYPES+=("$auth")
        ROLE_USERS+=("$username")
        ROLE_PASSWORDS+=("$password")
        ROLE_KEYS+=("$api_key")
        ROLE_ROUTES+=("${routes_line//$'\x1f'/$'\n'}")
    done <<< "$parse_output"

    ROLE_COUNT=${#ROLE_NAMES[@]}
    if [[ "$ROLE_COUNT" -eq 0 ]]; then
        log "Auth configuration at $AUTH_CONFIG produced no roles"
        ROLE_COUNT=0
        AUTH_CONFIG_ERROR="parse"
        return 0
    fi
    return 0
}

role_allows_route() {
    local idx="$1"
    local route="$2"

    if [[ -z "${ROLE_ROUTES[idx]}" ]]; then
        return 1
    fi

    while IFS= read -r allowed || [[ -n "$allowed" ]]; do
        allowed="$(trim "$allowed")"
        [[ -z "$allowed" ]] && continue
        if [[ "$allowed" == "$route" || "$allowed" == "*" ]]; then
            return 0
        fi
    done <<< "${ROLE_ROUTES[idx]}"

    return 1
}

extract_auth_value() {
    printf '%s' "${1:-}"
}

extract_api_key() {
    printf '%s' "${1:-}"
}

decode_basic_credentials() {
    local encoded="$1"
    printf '%s' "$encoded" | base64 -d 2>/dev/null || true
}

check_auth() {
    local auth_header="$1"
    local api_key_header="$2"
    local method="$3"
    local path="$4"

    load_auth_config

    AUTH_FAILURE_STATUS="401 Unauthorized"
    AUTH_FAILURE_HEADER=""
    AUTH_FAILURE_MESSAGE="Authentication required"

    [[ "$path" == "" ]] && path="/"
    local method_upper
    method_upper=$(uppercase "$method")
    local route="${method_upper} ${path}"

    if [[ -n "$AUTH_CONFIG_ERROR" ]]; then
        AUTH_FAILURE_STATUS="500 Internal Server Error"
        if [[ "$AUTH_CONFIG_ERROR" == "missing" ]]; then
            AUTH_FAILURE_MESSAGE="Authentication configuration missing"
        else
            AUTH_FAILURE_MESSAGE="Authentication configuration invalid"
        fi
        AUTH_FAILURE_HEADER=""
        return 1
    fi

    if [[ "$ROLE_COUNT" -eq 0 ]]; then
        AUTH_FAILURE_STATUS="500 Internal Server Error"
        AUTH_FAILURE_MESSAGE="Authentication configuration invalid"
        AUTH_FAILURE_HEADER=""
        return 1
    fi

    local header_value route_allowed=false failure_header=""
    header_value=$(extract_auth_value "$auth_header")
    local api_key_value=""
    api_key_value=$(extract_api_key "$api_key_header")

    for (( idx=0; idx<ROLE_COUNT; idx++ )); do
        if ! role_allows_route "$idx" "$route"; then
            continue
        fi
        route_allowed=true

        local auth_type="${ROLE_AUTH_TYPES[idx],,}"
        if [[ "$auth_type" == "apikey" ]]; then
            auth_type="api_key"
        fi
        case "$auth_type" in
            "basic")
                failure_header='WWW-Authenticate: Basic realm="ExpressVPN"'
                if [[ -z "$header_value" ]]; then
                    continue
                fi
                if [[ "$header_value" =~ ^[Bb]asic[[:space:]]+(.+)$ ]]; then
                    local decoded
                    decoded=$(decode_basic_credentials "${BASH_REMATCH[1]}")
                    local username password
                    IFS=':' read -r username password <<< "${decoded:-:}"
                    if [[ -n "$username" && -n "$password" ]] && \
                       [[ "$username" == "${ROLE_USERS[idx]}" && "$password" == "${ROLE_PASSWORDS[idx]}" ]]; then
                        return 0
                    fi
                fi
                ;;
            "api_key")
                if [[ -n "$api_key_value" ]]; then
                    if [[ "$api_key_value" == "${ROLE_KEYS[idx]}" && -n "$api_key_value" ]]; then
                        return 0
                    fi
                    continue
                fi
                if [[ "$header_value" =~ ^[Bb]earer[[:space:]]+(.+)$ ]]; then
                    local token="${BASH_REMATCH[1]}"
                    if [[ "$token" == "${ROLE_KEYS[idx]}" && -n "$token" ]]; then
                        return 0
                    fi
                fi
                ;;
            "none")
                return 0
                ;;
            *)
                continue
                ;;
        esac
    done

    if [[ "$route_allowed" == false ]]; then
        AUTH_FAILURE_STATUS="403 Forbidden"
        AUTH_FAILURE_MESSAGE="Route not permitted for configured credentials"
        AUTH_FAILURE_HEADER=""
    else
        AUTH_FAILURE_STATUS="401 Unauthorized"
        AUTH_FAILURE_MESSAGE="Authentication required"
        AUTH_FAILURE_HEADER="$failure_header"
    fi

    return 1
}

# "true" only for a deliberate disconnect (desired_connected is false). A missing
# or unreadable state file means the VPN is meant to be connected.
get_paused() {
    local paused
    paused=$(jq -r '.desired_connected == false' "$DESIRED_STATE_FILE" 2>/dev/null || true)
    [[ "$paused" == "true" ]] || paused="false"
    printf '%s' "$paused"
}

get_expressvpn_status() {
    local status connected="false" server="" ip="" state="" paused
    paused=$(get_paused)
    if status=$(expressvpnctl status 2>/dev/null); then
        state=$(timeout 3s expressvpnctl get connectionstate 2>/dev/null | trim || true)
        if [[ "$state" == "Connected" ]]; then
            connected="true"
        fi
        server=$(timeout 3s expressvpnctl get region 2>/dev/null | trim || true)
        ip=$(timeout 3s expressvpnctl get vpnip 2>/dev/null | trim || true)
        jq -n --arg connected "$connected" \
              --arg server "$server" \
              --arg ip "$ip" \
              --arg status "$status" \
              --argjson paused "$paused" \
              '{connected: ($connected == "true"), server: $server, ip: $ip, status: $status, paused: $paused}'
    else
        jq -n --argjson paused "$paused" \
            '{connected: false, server: "", ip: "", status: "ExpressVPN not running", paused: $paused}'
    fi
}

get_servers() {
    local servers
    if servers=$(expressvpnctl get regions 2>/dev/null); then
        printf '%s\n' "$servers" | jq -R -s 'split("\n") | map(select(length>0))'
    else
        jq -n '[]'
    fi
}

get_dns_info() {
    local resolv_conf="/etc/resolv.conf"
    local dns_entries=()
    if [[ -f "$resolv_conf" ]]; then
        while read -r line; do
            line=${line%$'\r'}
            if [[ "$line" =~ ^nameserver[[:space:]]+([^[:space:]]+) ]]; then
                dns_entries+=("${BASH_REMATCH[1]}")
            fi
        done < "$resolv_conf"
    fi

    local dns_json
    if ((${#dns_entries[@]} == 0)); then
        dns_json='[]'
    else
        dns_json=$(printf '%s\n' "${dns_entries[@]}" | jq -R -s 'split("\n") | map(select(length>0))')
    fi
    local resolv_content
    resolv_content=$(cat "$resolv_conf" 2>/dev/null || printf '')

    jq -n --argjson dns "$dns_json" --arg resolv "$resolv_content" '
        {
            dns_servers: $dns,
            resolv_conf: $resolv
        }'
}

get_public_ip() {
    local ip_info="" ip="" country="" city="" org=""

    if [[ -n "${BEARER:-}" ]]; then
        ip_info=$(curl -fsSL --max-time 10 -H "Authorization: Bearer ${BEARER}" "https://ipinfo.io" 2>/dev/null || printf '')
    fi

    if [[ -n "$ip_info" ]]; then
        ip=$(printf '%s' "$ip_info" | jq -r '.ip // empty' 2>/dev/null || printf '')
        country=$(printf '%s' "$ip_info" | jq -r '.country // empty' 2>/dev/null || printf '')
        city=$(printf '%s' "$ip_info" | jq -r '.city // empty' 2>/dev/null || printf '')
        org=$(printf '%s' "$ip_info" | jq -r '.org // empty' 2>/dev/null || printf '')
    fi

    if [[ -z "$ip" ]]; then
        ip=$(curl -fsSL --max-time 10 "https://ipinfo.io/ip" 2>/dev/null || printf '')
    fi

    jq -n --arg ip "$ip" \
          --arg country "$country" \
          --arg city "$city" \
          --arg organization "$org" \
          --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
          '{ip: $ip, country: $country, city: $city, organization: $organization, timestamp: $timestamp}'
}

run_dns_leak_test() {
    DNS_LEAK_STATUS_CODE="200 OK"
    DNS_LEAK_BODY=""
    local raw_result
    local timeout_secs="${DNS_LEAK_TIMEOUT:-30}"
    if ! raw_result=$(timeout -k 5 "$timeout_secs" env DNSLEAK_OUTPUT=json bash /expressvpn/dnsleaktest.sh 2>&1); then
        DNS_LEAK_STATUS_CODE="502 Bad Gateway"
        DNS_LEAK_BODY=$(jq -n --arg error "DNS leak test failed" \
              --arg raw "$raw_result" \
              --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
              '{error: $error, raw_output: $raw, timestamp: $timestamp}')
        return
    fi

    if ! printf '%s' "$raw_result" | jq -e . >/dev/null 2>&1; then
        DNS_LEAK_STATUS_CODE="502 Bad Gateway"
        DNS_LEAK_BODY=$(jq -n --arg error "DNS leak test returned invalid JSON" \
              --arg raw "$raw_result" \
              --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
              '{error: $error, raw_output: $raw, timestamp: $timestamp}')
        return
    fi

    local dns_json ip_info conclusion
    if ! dns_json=$(printf '%s' "$raw_result" | jq -c '[.[] | select(.type == "dns") | .ip]') \
      || ! ip_info=$(printf '%s' "$raw_result" | jq -c '(.[] | select(.type == "ip")) // {}') \
      || ! conclusion=$(printf '%s' "$raw_result" | jq -r '(.[] | select(.type == "conclusion") | .ip) // ""'); then
        DNS_LEAK_STATUS_CODE="502 Bad Gateway"
        DNS_LEAK_BODY=$(jq -n --arg error "DNS leak test output could not be parsed" \
              --arg raw "$raw_result" \
              --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
              '{error: $error, raw_output: $raw, timestamp: $timestamp}')
        return
    fi

    DNS_LEAK_BODY=$(jq -n --argjson dns "$dns_json" \
          --argjson ip "$ip_info" \
          --arg conclusion "$conclusion" \
          --arg raw "$raw_result" \
          --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
          '{dns_servers_found: $dns, ip_info: $ip, conclusion: $conclusion, raw_output: $raw, timestamp: $timestamp}')
}

run_cloudflare_speed_test() {
    SPEEDTEST_STATUS_CODE="200 OK"
    SPEEDTEST_BODY=""
    local timeout_secs="${CLOUDFLARE_SPEED_TIMEOUT:-120}"
    local output filtered

    if ! command -v cloudflare-speed-cli >/dev/null 2>&1; then
        SPEEDTEST_STATUS_CODE="500 Internal Server Error"
        SPEEDTEST_BODY=$(jq -n --arg error "cloudflare-speed-cli not installed" '{error: $error}')
        return
    fi

    if ! output=$(timeout -k 5 "$timeout_secs" cloudflare-speed-cli --json 2>&1); then
        SPEEDTEST_STATUS_CODE="502 Bad Gateway"
        SPEEDTEST_BODY=$(jq -n --arg error "cloudflare-speed-cli failed" \
              --arg raw "$output" \
              --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
              '{error: $error, raw_output: $raw, timestamp: $timestamp}')
        return
    fi

    filtered=$(printf '%s' "$output" | awk '
        /^Saved:[[:space:]]/ { exit }
        { print }
    ')
    if [[ -z "${filtered//[[:space:]]/}" ]] || ! printf '%s' "$filtered" | jq -e . >/dev/null 2>&1; then
        SPEEDTEST_STATUS_CODE="502 Bad Gateway"
        SPEEDTEST_BODY=$(jq -n --arg error "cloudflare-speed-cli returned invalid JSON" \
              --arg raw "$output" \
              --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
              '{error: $error, raw_output: $raw, timestamp: $timestamp}')
        return
    fi

    SPEEDTEST_BODY="$filtered"
}

run_control_op() {
    local op="$1"
    shift
    python3 - "$DESIRED_STATE_FILE" "$SCRIPT_DIR" "$op" "$@" <<'PY'
import fcntl, json, os, subprocess, sys, tempfile, time
from pathlib import Path

path = Path(sys.argv[1])
script_dir = sys.argv[2]
op = sys.argv[3]
args = sys.argv[4:]
path.parent.mkdir(parents=True, exist_ok=True)
control_lock_path = path.with_name(f".{path.name}-control.lock")


def write_state(desired_connected, target="", protocol=""):
    state_lock_path = path.with_name(f".{path.name}.lock")
    with open(state_lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            state = {}
            if path.exists():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        state = loaded
                except Exception:
                    state = {}
            if desired_connected is not None:
                state["desired_connected"] = bool(desired_connected)
            if target:
                state["target"] = target
            if protocol:
                state["protocol"] = protocol.lower()
            state["updated_at"] = round(time.time(), 3)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(state, fh, sort_keys=True)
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
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def run_ctl(cmd_args):
    try:
        proc = subprocess.run(
            cmd_args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
        return proc.returncode, proc.stdout.rstrip("\n")
    except OSError as exc:
        return 1, str(exc)


# Serialize control-API connect/disconnect operations with supervisor enforcement.
# Lock ordering: control lock (outer) -> desired-state lock (inner).
with open(control_lock_path, "a+", encoding="utf-8") as op_lock_fh:
    fcntl.flock(op_lock_fh.fileno(), fcntl.LOCK_EX)
    try:
        if op == "connect":
            success = False
            resolved = ""
            last_output = ""
            for candidate in args:
                rc, output = run_ctl(["expressvpnctl", "connect", candidate])
                last_output = output
                if rc == 0:
                    success = True
                    resolved = candidate
                    break
            if success:
                try:
                    write_state(True, target=resolved)
                except Exception as exc:
                    sys.stderr.write(f"[control-server] Failed to update desired state at {path}: {exc}\n")
                # ExpressVPN 14.4 can reorder evpn.OUTPUT ahead of the DNS whitelist chain
                # during connect; reassert OUTPUT rule 1 while holding the control lock.
                try:
                    sys.dont_write_bytecode = True
                    if script_dir not in sys.path:
                        sys.path.insert(0, script_dir)
                    import supervisor

                    supervisor.ensure_dns_whitelist_position(
                        log_fn=lambda msg: sys.stderr.write(f"[control-server] {msg}\n")
                    )
                except Exception as exc:
                    sys.stderr.write(f"[control-server] Failed to re-position DNS whitelist chain: {exc}\n")
            print(json.dumps({"success": success, "message": last_output, "server": resolved}))
        elif op == "disconnect":
            # Persist desired_connected=false before disconnecting so the supervisor
            # cannot observe desired_connected=true during teardown and reconnect.
            try:
                write_state(False)
            except Exception as exc:
                sys.stderr.write(f"[control-server] Failed to update desired state at {path}: {exc}\n")
            rc, output = run_ctl(["expressvpnctl", "disconnect"])
            print(json.dumps({"success": rc == 0, "message": output}))
        else:
            raise SystemExit(f"Unsupported control op: {op}")
    finally:
        fcntl.flock(op_lock_fh.fileno(), fcntl.LOCK_UN)
PY
}

connect_server() {
    local server="$1"
    local -a candidates=()
    local candidate result_json

    CONNECT_STATUS_CODE="200 OK"
    CONNECT_BODY=""

    while IFS= read -r candidate; do
        [[ -n "$candidate" ]] && candidates+=("$candidate")
    done < <(region_candidates "$server")

    if ! result_json=$(run_control_op connect "${candidates[@]}"); then
        CONNECT_STATUS_CODE="502 Bad Gateway"
        CONNECT_BODY=$(jq -n --arg error "Failed to execute connect operation" '{success: false, message: $error, server: ""}')
        return 0
    fi

    if [[ "$(printf '%s' "$result_json" | jq -r '.success // false')" != "true" ]]; then
        CONNECT_STATUS_CODE="502 Bad Gateway"
    fi

    CONNECT_BODY="$result_json"
    return 0
}

disconnect_vpn() {
    local result_json
    DISCONNECT_STATUS_CODE="200 OK"
    DISCONNECT_BODY=""

    if ! result_json=$(run_control_op disconnect); then
        DISCONNECT_STATUS_CODE="502 Bad Gateway"
        DISCONNECT_BODY=$(jq -n --arg error "Failed to execute disconnect operation" '{success: false, message: $error}')
        return 0
    fi

    if [[ "$(printf '%s' "$result_json" | jq -r '.success // false')" != "true" ]]; then
        DISCONNECT_STATUS_CODE="502 Bad Gateway"
    fi

    DISCONNECT_BODY="$result_json"
    return 0
}

health_status() {
    jq -n --arg status "ok" --arg timestamp "$(date -u +%Y-%m-%dT%H:%M:%SZ)" '
        {status: $status, timestamp: $timestamp}'
}

get_vpn_status() {
    local state="stopped"
    local connection_state
    connection_state=$(timeout 3s expressvpnctl get connectionstate 2>/dev/null | trim || true)
    if [[ "$connection_state" == "Connected" ]]; then
        state="running"
    fi
    jq -n --arg status "$state" --argjson paused "$(get_paused)" '{status: $status, paused: $paused}'
}

# Gluetun-compatible PUT /v1/vpn/status, applied through the same control
# operations as POST /v1/connect and POST /v1/disconnect.
set_vpn_status() {
    local body="$1"
    local requested target=""

    SET_STATUS_CODE="200 OK"
    SET_STATUS_BODY=""

    # Slurp so that empty bodies and trailing JSON documents are rejected.
    if ! printf '%s' "$body" | jq -es 'length == 1 and (.[0] | type == "object" and keys == ["status"]
            and (.status == "running" or .status == "stopped"))' >/dev/null 2>&1; then
        SET_STATUS_CODE="400 Bad Request"
        SET_STATUS_BODY=$(jq -n --arg error 'Body must be {"status":"running"} or {"status":"stopped"}' \
            '{success: false, error: $error}')
        return 0
    fi
    requested=$(printf '%s' "$body" | jq -r '.status')

    if [[ "$requested" == "running" ]]; then
        target=$(jq -r 'if (.target | type) == "string" then .target else empty end' "$DESIRED_STATE_FILE" 2>/dev/null || true)
        connect_server "${target:-${SERVER:-smart}}"
        SET_STATUS_CODE="$CONNECT_STATUS_CODE"
        SET_STATUS_BODY="$CONNECT_BODY"
    else
        disconnect_vpn
        SET_STATUS_CODE="$DISCONNECT_STATUS_CODE"
        SET_STATUS_BODY="$DISCONNECT_BODY"
    fi

    if [[ "$SET_STATUS_CODE" == "200 OK" ]]; then
        SET_STATUS_BODY=$(jq -n --arg outcome "$requested" '{outcome: $outcome}')
    fi
    return 0
}

get_vpn_settings() {
    local protocol="" region="" allowlan=""
    protocol=$(timeout 3s expressvpnctl get protocol 2>/dev/null | trim || true)
    region=$(timeout 3s expressvpnctl get region 2>/dev/null | trim || true)
    allowlan=$(timeout 3s expressvpnctl get allowlan 2>/dev/null | trim || true)
    jq -n --arg protocol "$protocol" \
          --arg region "$region" \
          --arg allowlan "$allowlan" \
          '{protocol: $protocol, region: $region, allow_lan: $allowlan}'
}

update_vpn_settings() {
    local body="$1"
    local protocol="" region="" allow_lan=""
    local errors=()
    local applied=()
    local desired_region=""
    local desired_protocol=""

    UPDATE_STATUS_CODE="200 OK"
    UPDATE_BODY=""

    if [[ -z "$body" ]]; then
        UPDATE_STATUS_CODE="400 Bad Request"
        UPDATE_BODY=$(jq -n --arg error "Missing JSON body" '{success: false, error: $error}')
        return 0
    fi

    if ! is_json_object "$body"; then
        UPDATE_STATUS_CODE="400 Bad Request"
        UPDATE_BODY=$(jq -n --arg error "Invalid JSON body" '{success: false, error: $error}')
        return 0
    fi

    if printf '%s' "$body" | jq -e 'has("protocol") and .protocol != null and (.protocol | type) != "string"' >/dev/null 2>&1 \
      || printf '%s' "$body" | jq -e 'has("region") and .region != null and (.region | type) != "string"' >/dev/null 2>&1; then
        UPDATE_STATUS_CODE="400 Bad Request"
        UPDATE_BODY=$(jq -n --arg error "protocol and region must be strings" '{success: false, error: $error}')
        return 0
    fi

    if printf '%s' "$body" | jq -e 'has("protocol") and (.protocol | type) == "string" and (.protocol | explode | any(. < 32 or . == 127))' >/dev/null 2>&1; then
        UPDATE_STATUS_CODE="400 Bad Request"
        UPDATE_BODY=$(jq -n --arg error "Invalid protocol value" '{success: false, error: $error}')
        return 0
    fi

    if printf '%s' "$body" | jq -e 'has("region") and (.region | type) == "string" and (.region | explode | any(. < 32 or . == 127))' >/dev/null 2>&1; then
        UPDATE_STATUS_CODE="400 Bad Request"
        UPDATE_BODY=$(jq -n --arg error "Invalid region value" '{success: false, error: $error}')
        return 0
    fi

    if printf '%s' "$body" | jq -e 'has("allow_lan") and (((.allow_lan | type) == "boolean" or ((.allow_lan | type) == "string" and ((.allow_lan | ascii_downcase) == "true" or (.allow_lan | ascii_downcase) == "false"))) | not)' >/dev/null 2>&1; then
        UPDATE_STATUS_CODE="400 Bad Request"
        UPDATE_BODY=$(jq -n --arg error "allow_lan must be true or false" '{success: false, error: $error}')
        return 0
    fi

    if ! protocol=$(printf '%s' "$body" | jq -r 'if has("protocol") then (.protocol // "" | tostring) else empty end' 2>/dev/null) \
      || ! region=$(printf '%s' "$body" | jq -r 'if has("region") then (.region // "" | tostring) else empty end' 2>/dev/null) \
      || ! allow_lan=$(printf '%s' "$body" | jq -r 'if has("allow_lan") then (.allow_lan | tostring) else empty end' 2>/dev/null); then
        UPDATE_STATUS_CODE="500 Internal Server Error"
        UPDATE_BODY=$(jq -n --arg error "Failed to parse settings payload" '{success: false, error: $error}' 2>/dev/null || printf '{"success":false,"error":"Failed to parse settings payload"}')
        return 0
    fi

    if [[ -z "$protocol" && -z "$region" && -z "$allow_lan" ]]; then
        UPDATE_STATUS_CODE="400 Bad Request"
        UPDATE_BODY=$(jq -n --arg error "No supported settings provided" '{success: false, error: $error}')
        return 0
    fi

    if [[ -n "$protocol" ]]; then
        protocol="${protocol,,}"
        case "$protocol" in
            auto|lightwayudp|lightwaytcp|openvpnudp|openvpntcp|wireguard) ;;
            *)
                UPDATE_STATUS_CODE="400 Bad Request"
                UPDATE_BODY=$(jq -n --arg error "Unsupported protocol: ${protocol}" '{success: false, error: $error}')
                return 0
                ;;
        esac
    fi

    if [[ -n "$allow_lan" ]]; then
        allow_lan="${allow_lan,,}"
        if [[ "$allow_lan" != "true" && "$allow_lan" != "false" ]]; then
            UPDATE_STATUS_CODE="400 Bad Request"
            UPDATE_BODY=$(jq -n --arg error "allow_lan must be true or false" '{success: false, error: $error}')
            return 0
        fi
    fi

    if [[ -n "$protocol" ]]; then
        if expressvpnctl set protocol "$protocol" >/dev/null 2>&1; then
            applied+=("protocol")
            desired_protocol="$protocol"
        else
            errors+=("protocol")
        fi
    fi

    if [[ -n "$region" ]]; then
        local resolved_region
        if resolved_region=$(set_region "$region"); then
            applied+=("region")
            region="$resolved_region"
            desired_region="$resolved_region"
        else
            errors+=("region")
        fi
    fi

    if [[ -n "$allow_lan" ]]; then
        if expressvpnctl set allowlan "$allow_lan" >/dev/null 2>&1; then
            applied+=("allow_lan")
        else
            errors+=("allow_lan")
        fi
    fi

    if [[ -n "$desired_region" || -n "$desired_protocol" ]]; then
        write_desired_state "" "$desired_region" "$desired_protocol"
    fi

    local errors_json applied_json
    errors_json=$(printf '%s\n' "${errors[@]}" | jq -R -s 'split("\n") | map(select(length>0))')
    applied_json=$(printf '%s\n' "${applied[@]}" | jq -R -s 'split("\n") | map(select(length>0))')

    if ((${#errors[@]} > 0)); then
        UPDATE_STATUS_CODE="500 Internal Server Error"
        UPDATE_BODY=$(jq -n --argjson errors "$errors_json" --argjson applied "$applied_json" \
            '{success: false, errors: $errors, applied: $applied}')
        return 0
    fi

    UPDATE_BODY=$(jq -n --argjson applied "$applied_json" --arg region "$region" \
        '{success: true, applied: $applied, region: $region}')
    return 0
}

get_public_ip_short() {
    local ip
    ip=$(get_public_ip | jq -r '.ip // empty' 2>/dev/null || printf '')
    jq -n --arg public_ip "$ip" '{public_ip: $public_ip}'
}

get_dns_status() {
    local dns_entries
    dns_entries=$(get_dns_info | jq -r '.dns_servers | length' 2>/dev/null || echo 0)
    if [[ "$dns_entries" -gt 0 ]]; then
        jq -n --arg status "running" '{status: $status}'
    else
        jq -n --arg status "stopped" '{status: $status}'
    fi
}

handle_http_request() {
    local method="$1"
    local full_path="$2"
    local auth_header="$3"
    local api_key_header="$4"
    local body="$5"

    local path="${full_path%%\?*}"
    [[ -z "$path" ]] && path="/"

    if ! check_auth "$auth_header" "$api_key_header" "$method" "$path"; then
        local error_body
        error_body=$(jq -n --arg error "$AUTH_FAILURE_MESSAGE" '{error: $error}')
        http_response "$AUTH_FAILURE_STATUS" "application/json" "$error_body" "$AUTH_FAILURE_HEADER"
        return 0
    fi

    local method_upper
    method_upper=$(uppercase "$method")

    case "${method_upper} $path" in
        "GET /v1/status")
            http_response "200 OK" "application/json" "$(get_expressvpn_status)"
            ;;
        "GET /v1/vpn/status")
            http_response "200 OK" "application/json" "$(get_vpn_status)"
            ;;
        "PUT /v1/vpn/status")
            set_vpn_status "$body"
            http_response "${SET_STATUS_CODE}" "application/json" "${SET_STATUS_BODY}"
            ;;
        "GET /v1/vpn/settings")
            http_response "200 OK" "application/json" "$(get_vpn_settings)"
            ;;
        "POST /v1/vpn/settings")
            update_vpn_settings "$body"
            http_response "${UPDATE_STATUS_CODE}" "application/json" "${UPDATE_BODY}"
            ;;
        "GET /v1/ip")
            http_response "200 OK" "application/json" "$(get_public_ip)"
            ;;
        "GET /v1/publicip/ip")
            http_response "200 OK" "application/json" "$(get_public_ip_short)"
            ;;
        "GET /v1/dns")
            http_response "200 OK" "application/json" "$(get_dns_info)"
            ;;
        "GET /v1/dns/status")
            http_response "200 OK" "application/json" "$(get_dns_status)"
            ;;
        "GET /v1/dnsleak")
            run_dns_leak_test
            http_response "${DNS_LEAK_STATUS_CODE}" "application/json" "${DNS_LEAK_BODY}"
            ;;
        "GET /v1/speedtest")
            run_cloudflare_speed_test
            http_response "${SPEEDTEST_STATUS_CODE}" "application/json" "${SPEEDTEST_BODY}"
            ;;
        "GET /v1/servers")
            http_response "200 OK" "application/json" "$(get_servers)"
            ;;
        "GET /v1/health")
            http_response "200 OK" "application/json" "$(health_status)"
            ;;
        "POST /v1/connect")
            if [[ -n "$body" ]] && ! is_json_object "$body"; then
                json_error_response "400 Bad Request" "Invalid JSON body"
                return 0
            fi
            if [[ -n "$body" ]] && printf '%s' "$body" | jq -e 'has("server") and .server != null and (.server | type) != "string"' >/dev/null 2>&1; then
                json_error_response "400 Bad Request" "server must be a string"
                return 0
            fi
            local server="smart"
            if [[ -n "$body" ]]; then
                local parsed_server
                if ! parsed_server=$(printf '%s' "$body" | jq -r 'if (.server | type) == "string" then .server else empty end' 2>/dev/null); then
                    json_error_response "500 Internal Server Error" "Failed to parse connect payload"
                    return 0
                fi
                if [[ -n "$parsed_server" ]]; then
                    server="$parsed_server"
                fi
            fi
            connect_server "$server"
            http_response "${CONNECT_STATUS_CODE}" "application/json" "${CONNECT_BODY}"
            ;;
        "POST /v1/disconnect")
            if [[ -n "$body" ]] && ! is_json_object "$body"; then
                json_error_response "400 Bad Request" "Invalid JSON body"
                return 0
            fi
            disconnect_vpn
            http_response "${DISCONNECT_STATUS_CODE}" "application/json" "${DISCONNECT_BODY}"
            ;;
        *)
            case "$path" in
                /v1/status|/v1/vpn/status|/v1/vpn/settings|/v1/ip|/v1/publicip/ip|/v1/dns|/v1/dns/status|/v1/dnsleak|/v1/speedtest|/v1/servers|/v1/health|/v1/connect|/v1/disconnect)
                    json_error_response "405 Method Not Allowed" "Method not allowed"
                    ;;
                *)
                    local error_body
                    error_body=$(jq -n --arg error "Endpoint not found" '{error: $error}')
                    http_response "404 Not Found" "application/json" "$error_body"
                    ;;
            esac
            ;;
    esac
    return 0
}

handle_connection() {
    local parsed_json
    parsed_json=$(python3 "$HTTP_REQUEST_PARSER" \
        "$MAX_REQUEST_LINE_BYTES" "$MAX_HEADER_BYTES" "$MAX_HEADER_COUNT" "$MAX_BODY_BYTES" 2>/dev/null || true)
    if [[ -z "$parsed_json" ]]; then
        json_error_response "500 Internal Server Error" "Request parsing failed"
        return 0
    fi

    local ok
    ok=$(jq -r '.ok // false' <<<"$parsed_json" 2>/dev/null || printf 'false')
    if [[ "$ok" != "true" ]]; then
        local err_status err_message
        err_status=$(jq -r '.status // "400 Bad Request"' <<<"$parsed_json" 2>/dev/null || printf '400 Bad Request')
        err_message=$(jq -r '.message // "Malformed request"' <<<"$parsed_json" 2>/dev/null || printf 'Malformed request')
        json_error_response "$err_status" "$err_message"
        return 0
    fi

    local method path version auth_header api_key_header body body_b64
    method=$(jq -r '.method // ""' <<<"$parsed_json")
    path=$(jq -r '.path // "/"' <<<"$parsed_json")
    version=$(jq -r '.version // ""' <<<"$parsed_json")
    auth_header=$(jq -r '.authorization // ""' <<<"$parsed_json")
    api_key_header=$(jq -r '.api_key // ""' <<<"$parsed_json")
    body_b64=$(jq -r '.body_b64 // ""' <<<"$parsed_json")

    body=""
    if [[ -n "$body_b64" ]]; then
        if ! body=$(printf '%s' "$body_b64" | base64 -d 2>/dev/null); then
            json_error_response "400 Bad Request" "Invalid request body encoding"
            return 0
        fi
    fi

    log "Incoming request: ${method} ${path} ${version}"
    handle_http_request "$method" "$path" "$auth_header" "$api_key_header" "$body"
}

start_server() {
    log "Starting ExpressVPN control server on $CONTROL_IP:$CONTROL_PORT"

    local exec_cmd
    printf -v exec_cmd 'env AUTH_CONFIG=%q CONTROL_PORT=%q CONTROL_IP=%q /expressvpn/control-server.sh --handle' \
        "$AUTH_CONFIG" "$CONTROL_PORT" "$CONTROL_IP"

    local listen_addr="TCP-LISTEN:${CONTROL_PORT},reuseaddr,fork"
    if [[ "$CONTROL_IP" != "0.0.0.0" ]]; then
        listen_addr+=",bind=${CONTROL_IP}"
    fi

    local rapid_failures=0
    local max_rapid_failures=3
    local rapid_window_secs=5
    local start_ts elapsed rc

    while true; do
        start_ts=$SECONDS
        if socat -T30 "${listen_addr}" EXEC:"${exec_cmd}",pipes >/dev/null 2>&1; then
            rapid_failures=0
            continue
        else
            rc=$?
        fi
        elapsed=$((SECONDS - start_ts))
        if (( elapsed >= rapid_window_secs )); then
            rapid_failures=1
        else
            rapid_failures=$((rapid_failures + 1))
        fi
        if (( rapid_failures >= max_rapid_failures )); then
            log "socat failed ${rapid_failures} times rapidly (last exit code ${rc}); exiting for supervisor backoff"
            return "$rc"
        fi
        log "socat terminated with error (code ${rc}), retrying in 1s (${rapid_failures}/${max_rapid_failures})"
        sleep 1
    done
}

if [[ "${1:-}" == "--handle" ]]; then
    handle_connection
    exit 0
fi

trap 'log "Shutting down control server"; exit 0' INT TERM

start_server
