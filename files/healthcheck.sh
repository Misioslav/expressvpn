#!/bin/bash
set -euo pipefail

xvpn_cmd() {
    expressvpnctl "$@"
}

resolve_check_ip() {
    if [[ ${DDNS+x} ]]; then
        [[ -z ${DDNS:-} ]] && return

        local resolved
        resolved=$(getent ahostsv4 "$DDNS" 2>/dev/null | awk 'NR==1 { print $1 }') || true
        if [[ -z $resolved ]]; then
            # Fallback to any family (likely IPv6) so we still perform the check
            resolved=$(getent hosts "$DDNS" 2>/dev/null | awk 'NR==1 { print $1 }') || true
        fi
        [[ -n $resolved ]] && echo "$resolved"
        return
    fi

    if [[ -n ${IP:-} ]]; then
        echo "$IP"
    fi
}

notify_healthcheck() {
    local suffix="$1"
    [[ -z ${HEALTHCHECK:-} ]] && return

    curl -fsS --max-time 10 "https://hc-ping.com/${HEALTHCHECK}${suffix}"
}

main() {
    local failure_flag="/tmp/expressvpn/reconnect-failure.flag"
    if [[ -f "${failure_flag}" ]]; then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    local target_ip
    target_ip=$(resolve_check_ip || true)

    if [[ -z $target_ip ]]; then
        if [[ ${DDNS+x} ]]; then
            notify_healthcheck "/fail" || true
            exit 1
        fi

        exit 0
    fi

    local -a curl_args=(-fsSL --max-time 10)
    if [[ -n ${BEARER:-} ]]; then
        curl_args+=(-H "Authorization: Bearer ${BEARER}")
    fi
    curl_args+=("https://ipinfo.io")

    local express_ip
    if ! express_ip=$(curl "${curl_args[@]}" | jq -r '.ip'); then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    if [[ -z $express_ip || $express_ip == "null" ]]; then
        notify_healthcheck "/fail" || true
        exit 1
    fi

    if [[ "$target_ip" == "$express_ip" ]]; then
        notify_healthcheck "/fail" || true
        xvpn_cmd disconnect || true
        xvpn_cmd connect "${SERVER:-smart}" || true
        exit 1
    fi

    notify_healthcheck "" || true
    exit 0
}

main
