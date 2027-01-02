#!/bin/sh
# Render the 3proxy config from the environment and start 3proxy.
#
# Fails fast when HTTP_PROXY_USER / HTTP_PROXY_PASS are unset, empty,
# placeholder values, or contain characters that could break out of
# the single 3proxy "users" line (whitespace, ':', quotes, '#', '\').
set -eu
umask 077

: "${HTTP_PROXY_USER:?HTTP_PROXY_USER is required}"
: "${HTTP_PROXY_PASS:?HTTP_PROXY_PASS is required}"

case "$HTTP_PROXY_USER" in
    changeme|change-me*|replace-*|your-*)
        echo "3proxy-entrypoint: HTTP_PROXY_USER still holds a placeholder value" >&2
        exit 1
        ;;
esac
case "$HTTP_PROXY_PASS" in
    changeme|change-me*|replace-*|your-*)
        echo "3proxy-entrypoint: HTTP_PROXY_PASS still holds a placeholder value" >&2
        exit 1
        ;;
esac

for value_name in HTTP_PROXY_USER HTTP_PROXY_PASS; do
    case "$value_name" in
        HTTP_PROXY_USER) value="$HTTP_PROXY_USER" ;;
        HTTP_PROXY_PASS) value="$HTTP_PROXY_PASS" ;;
    esac
    case "$value" in
        *' '*|*':'*|*'"'*|*"'"*|*'#'*|*'\'*)
            echo "3proxy-entrypoint: $value_name contains a forbidden character (space, ':', quote, '#' or backslash)" >&2
            exit 1
            ;;
    esac
done

# Prefer the first nameserver from the shared namespace's resolv.conf
# (the ExpressVPN container's resolver); fall back to a public resolver.
nserver=""
if [ -r /etc/resolv.conf ]; then
    nserver=$(awk '$1 == "nameserver" { sub(/%.*/, "", $2); print $2; exit }' /etc/resolv.conf 2>/dev/null || true)
fi
case "$nserver" in
    *[!0-9.:a-fA-F]*|'')
        nserver="1.1.1.1"
        ;;
esac

config="/tmp/3proxy.cfg"
{
    printf 'log\n'
    printf 'nserver %s\n' "$nserver"
    printf 'auth strong\n'
    printf 'users %s:CL:%s\n' "$HTTP_PROXY_USER" "$HTTP_PROXY_PASS"
    printf 'allow %s\n' "$HTTP_PROXY_USER"
    printf 'parent 1000 socks5 127.0.0.1 1080\n'
    # The listener must bind all container interfaces: Docker delivers
    # the host-loopback-published port to this namespace's interface
    # address, not to loopback. The host-side publish is loopback-only
    # and basic auth above is required before any forwarding, but do
    # not publish this port beyond loopback without TLS/firewalling.
    printf 'proxy -n -p3128 -i0.0.0.0\n'
    printf 'flush\n'
} > "$config"
chmod 600 "$config"

exec /bin/3proxy "$config"
