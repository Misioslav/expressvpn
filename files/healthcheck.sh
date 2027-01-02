#!/bin/bash
set -euo pipefail

FAILURE_FLAG_PATH="/tmp/expressvpn/reconnect-failure.flag"
HEALTH_STATUS_FILE="/tmp/expressvpn/service-health.json"
HEALTH_STATUS_MAX_BYTES=262144
HEALTH_STATUS_FUTURE_SKEW_SECONDS=60

MAX_GETENT_TIMEOUT=4
MAX_IPINFO_TIMEOUT=8
MAX_PING_TIMEOUT=4
MAX_PARSE_TIMEOUT=2
PING_RESERVE_SECONDS=4

START_SECONDS=$SECONDS

parse_positive_int() {
    local raw="${1:-}"
    local default_val="$2"
    if [[ "$raw" =~ ^[0-9]+$ ]] && (( raw > 0 )); then
        echo "$raw"
        return
    fi
    echo "$default_val"
}

BUDGET_SECONDS=$(parse_positive_int "${HEALTHCHECK_BUDGET_SECONDS:-}" 25)

default_health_max_age() {
    local interval_raw="${CONNECTION_CHECK_INTERVAL:-30}"
    local max_age=120
    if [[ "$interval_raw" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
        local computed
        computed=$(awk -v iv="$interval_raw" 'BEGIN { v = iv * 3; c = int(v); if (c < v) c++; if (c < 120) c = 120; print c }')
        if [[ "$computed" =~ ^[0-9]+$ ]] && (( computed > 0 )); then
            max_age="$computed"
        fi
    fi
    echo "$max_age"
}

remaining_budget() {
    local elapsed=$(( SECONDS - START_SECONDS ))
    local remaining=$(( BUDGET_SECONDS - elapsed ))
    if (( remaining < 0 )); then
        remaining=0
    fi
    echo "$remaining"
}

check_call_timeout() {
    local max_for_call="$1"
    local available
    available=$(remaining_budget)

    local ping_reserve=0
    if [[ -n ${HEALTHCHECK:-} ]]; then
        if (( BUDGET_SECONDS > PING_RESERVE_SECONDS + 2 )); then
            ping_reserve=$PING_RESERVE_SECONDS
        elif (( BUDGET_SECONDS > 2 )); then
            ping_reserve=1
        fi
    fi

    available=$(( available - ping_reserve ))
    if (( available <= 0 )); then
        echo 0
        return
    fi
    if (( available > max_for_call )); then
        echo "$max_for_call"
        return
    fi
    echo "$available"
}

ping_call_timeout() {
    local available
    available=$(remaining_budget)
    if (( available <= 0 )); then
        echo 0
        return
    fi
    if (( available > MAX_PING_TIMEOUT )); then
        echo "$MAX_PING_TIMEOUT"
        return
    fi
    echo "$available"
}

run_with_timeout() {
    local limit="$1"
    shift
    if (( limit <= 0 )); then
        return 124
    fi
    timeout -k 1 "$limit" "$@"
}

first_ip_of_family() {
    local wanted_family="$1"
    local text="$2"
    local cap
    cap=$(check_call_timeout "$MAX_PARSE_TIMEOUT")
    if (( cap <= 0 )); then
        return 1
    fi
    printf '%s\n' "$text" | run_with_timeout "$cap" python3 -c '
import ipaddress, sys
wanted = int(sys.argv[1])
for line in sys.stdin:
    parts = line.split()
    if not parts:
        continue
    raw = parts[0].strip()
    if not raw or "%" in raw:
        continue
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        continue
    if addr.version == wanted:
        print(f"{addr.version}\t{addr.compressed}")
        raise SystemExit(0)
raise SystemExit(1)
' "$wanted_family" 2>/dev/null
}

normalize_ip() {
    local candidate="$1"
    local cap
    cap=$(check_call_timeout "$MAX_PARSE_TIMEOUT")
    if (( cap <= 0 )); then
        return 1
    fi
    run_with_timeout "$cap" python3 -c '
import ipaddress, sys
raw = sys.argv[1].strip()
if not raw or "%" in raw:
    raise SystemExit(1)
try:
    addr = ipaddress.ip_address(raw)
except ValueError:
    raise SystemExit(1)
print(f"{addr.version}\t{addr.compressed}")
' "$candidate" 2>/dev/null
}

check_service_health() {
    if [[ ! -e "$HEALTH_STATUS_FILE" ]]; then
        return 0
    fi
    if [[ -L "$HEALTH_STATUS_FILE" || ! -f "$HEALTH_STATUS_FILE" ]]; then
        echo "healthcheck: ignoring non-regular service-health.json" >&2
        return 0
    fi
    if [[ ! -r "$HEALTH_STATUS_FILE" ]]; then
        echo "healthcheck: ignoring unreadable service-health.json" >&2
        return 0
    fi

    local file_size
    if ! file_size=$(wc -c < "$HEALTH_STATUS_FILE" 2>/dev/null); then
        return 0
    fi
    file_size="${file_size//[[:space:]]/}"
    if [[ ! "$file_size" =~ ^[0-9]+$ ]] || (( file_size == 0 || file_size > HEALTH_STATUS_MAX_BYTES )); then
        echo "healthcheck: ignoring oversized or empty service-health.json" >&2
        return 0
    fi

    local parse_cap
    parse_cap=$(check_call_timeout "$MAX_PARSE_TIMEOUT")
    if (( parse_cap <= 0 )); then
        echo "healthcheck: time budget exhausted before reading service-health.json" >&2
        return 0
    fi

    local parsed
    if ! parsed=$(run_with_timeout "$parse_cap" jq -r '
        if type != "object" then "invalid"
        elif (.healthy | type) != "boolean" then "invalid"
        elif (.updated_at | type) != "number" or (.updated_at | isfinite | not) then "invalid"
        else
            (if .healthy then "healthy" else "unhealthy" end),
            (.updated_at | floor | tostring),
            (
                if (.services | type) == "object" then
                    [.services | to_entries[] | select((.value | type) == "object" and .value.healthy == false) | .key] | join(",")
                else
                    ""
                end
            )
        end
    ' "$HEALTH_STATUS_FILE" 2>/dev/null); then
        echo "healthcheck: ignoring invalid service-health.json" >&2
        return 0
    fi

    local -a lines=()
    mapfile -t lines <<<"$parsed"
    local status="${lines[0]:-invalid}"
    local updated_at="${lines[1]:-}"
    local unhealthy_services="${lines[2]:-}"

    if [[ "$status" != "healthy" && "$status" != "unhealthy" ]]; then
        echo "healthcheck: ignoring invalid service-health.json" >&2
        return 0
    fi
    if [[ ! "$updated_at" =~ ^-?[0-9]+$ ]]; then
        echo "healthcheck: ignoring service-health.json with invalid timestamp" >&2
        return 0
    fi

    local now max_age age
    now=$(date +%s)
    max_age=$(parse_positive_int "${HEALTH_STATUS_MAX_AGE_SECONDS:-}" "$(default_health_max_age)")
    age=$(( now - updated_at ))
    if (( age > max_age )); then
        echo "healthcheck: ignoring stale service-health.json (age=${age}s, max=${max_age}s)" >&2
        return 0
    fi
    if (( age < -HEALTH_STATUS_FUTURE_SKEW_SECONDS )); then
        echo "healthcheck: ignoring service-health.json with future timestamp" >&2
        return 0
    fi

    if [[ "$status" == "unhealthy" ]]; then
        if [[ -n "$unhealthy_services" ]]; then
            echo "healthcheck: supervisor reports unhealthy (${unhealthy_services})" >&2
        else
            echo "healthcheck: supervisor reports unhealthy" >&2
        fi
        return 1
    fi

    return 0
}

# Returns:
#   0 -> stdout is "<family>\t<normalized-ip>"
#   1 -> target configured (DDNS set or IP non-empty) but empty/invalid/unresolved/timed out
#   2 -> no target configured (DDNS unset and IP unset/empty)
resolve_check_target() {
    if [[ ${DDNS+x} ]]; then
        local ddns="${DDNS:-}"
        [[ -z $ddns ]] && return 1
        if [[ "$ddns" == -* || "$ddns" =~ [[:space:]] ]]; then
            echo "healthcheck: invalid DDNS hostname" >&2
            return 1
        fi

        local v4_timeout v4_output resolved
        v4_timeout=$(check_call_timeout "$MAX_GETENT_TIMEOUT")
        if (( v4_timeout <= 0 )); then
            echo "healthcheck: time budget exhausted before IPv4 DDNS lookup" >&2
            return 1
        fi
        v4_output=$(run_with_timeout "$v4_timeout" getent ahostsv4 "$ddns" 2>/dev/null) || true
        if [[ -n $v4_output ]]; then
            if resolved=$(first_ip_of_family 4 "$v4_output"); then
                printf '%s\n' "$resolved"
                return 0
            fi
        fi

        local v6_timeout v6_output
        v6_timeout=$(check_call_timeout "$MAX_GETENT_TIMEOUT")
        if (( v6_timeout <= 0 )); then
            echo "healthcheck: time budget exhausted before IPv6 DDNS lookup" >&2
            return 1
        fi
        v6_output=$(run_with_timeout "$v6_timeout" getent ahostsv6 "$ddns" 2>/dev/null) || true
        if [[ -n $v6_output ]]; then
            if resolved=$(first_ip_of_family 6 "$v6_output"); then
                printf '%s\n' "$resolved"
                return 0
            fi
        fi
        return 1
    fi

    if [[ -n ${IP:-} ]]; then
        local parsed
        if ! parsed=$(normalize_ip "$IP"); then
            echo "healthcheck: invalid IP value" >&2
            return 1
        fi
        printf '%s\n' "$parsed"
        return 0
    fi

    return 2
}

notify_healthcheck() {
    local suffix="$1"
    [[ -z ${HEALTHCHECK:-} ]] && return 0

    local ping_cap
    ping_cap=$(ping_call_timeout)
    if (( ping_cap <= 0 )); then
        echo "healthcheck: skipping hc-ping notification (time budget exhausted)" >&2
        return 0
    fi

    local connect_timeout=$(( ping_cap < 3 ? ping_cap : 3 ))
    run_with_timeout "$ping_cap" curl -fsS --connect-timeout "$connect_timeout" --max-time "$ping_cap" "https://hc-ping.com/${HEALTHCHECK}${suffix}"
}

main() {
    if [[ -f "${FAILURE_FLAG_PATH}" ]]; then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    if ! check_service_health; then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    local target_info=""
    local resolve_rc=0
    target_info=$(resolve_check_target) || resolve_rc=$?
    if (( resolve_rc == 2 )); then
        exit 0
    fi
    if (( resolve_rc != 0 )) || [[ -z $target_info ]]; then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    local target_family="${target_info%%$'\t'*}"
    local target_ip="${target_info#*$'\t'}"

    local curl_cap
    curl_cap=$(check_call_timeout "$MAX_IPINFO_TIMEOUT")
    if (( curl_cap <= 0 )); then
        echo "healthcheck: time budget exhausted before ipinfo lookup" >&2
        notify_healthcheck "/fail" || true
        exit 1
    fi
    local connect_timeout=$(( curl_cap < 4 ? curl_cap : 4 ))

    local -a curl_args=(-fsSL --connect-timeout "$connect_timeout" --max-time "$curl_cap")
    if [[ "$target_family" == "6" ]]; then
        curl_args+=(-6)
    else
        curl_args+=(-4)
    fi
    if [[ -n ${BEARER:-} ]]; then
        curl_args+=(-H "Authorization: Bearer ${BEARER}")
    fi
    curl_args+=("https://ipinfo.io")

    local response
    if ! response=$(run_with_timeout "$curl_cap" curl "${curl_args[@]}"); then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    local jq_cap
    jq_cap=$(check_call_timeout "$MAX_PARSE_TIMEOUT")
    if (( jq_cap <= 0 )); then
        echo "healthcheck: time budget exhausted before parsing ipinfo response" >&2
        notify_healthcheck "/fail" || true
        exit 1
    fi

    local express_raw
    if ! express_raw=$(printf '%s' "$response" | run_with_timeout "$jq_cap" jq -r 'if type == "object" and (.ip | type) == "string" then .ip else empty end'); then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    if [[ -z $express_raw || $express_raw == "null" ]]; then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    local express_info
    if ! express_info=$(normalize_ip "$express_raw"); then
        echo "healthcheck: invalid public IP returned by ipinfo.io" >&2
        notify_healthcheck "/fail" || true
        exit 1
    fi

    local express_family="${express_info%%$'\t'*}"
    local express_ip="${express_info#*$'\t'}"

    if [[ "$target_family" != "$express_family" ]]; then
        echo "healthcheck: address family mismatch (expected IPv${target_family}, got IPv${express_family})" >&2
        notify_healthcheck "/fail" || true
        exit 1
    fi

    if [[ "$target_ip" == "$express_ip" ]]; then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    notify_healthcheck "" || true
    exit 0
}

main
