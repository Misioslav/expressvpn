# Live Acceptance Runbook (E06 6.4)

Manual, person-run acceptance for a rebuilt ExpressVPN image on a real host with
an ExpressVPN account, `/dev/net/tun` and `NET_ADMIN`. Automated tests use fakes
and local endpoints; this runbook proves the container works end-to-end.

**Never record or commit credentials, activation codes, API keys, SOCKS
passwords, tokens, `.env` contents or private user data. Record only non-secret
evidence.**

## Prerequisites

- Rebuilt image containing the hardened runtime (local tag/digest recorded below).
- Real ExpressVPN account activation `CODE` supplied locally (not in shell history
  or committed files).
- Linux host/VM with `/dev/net/tun` available to Docker, or a Docker Desktop /
  OrbStack environment that exposes TUN to containers.
- A local non-committed env file or shell session for test-only credentials.

## Build and inspect

Build locally (do not push to a registry unless intentionally releasing):

```bash
# Use the host architecture or choose linux/amd64 / linux/arm64 explicitly.
docker buildx build --platform linux/arm64 -t local/expressvpn:live . --load
# or: docker buildx build --platform linux/amd64 -t local/expressvpn:live . --load
docker image inspect local/expressvpn:live --format '{{.Id}} {{.Architecture}} {{.RepoDigests}}'
```

Record image tag, image ID/digest, host architecture and kernel.

## Run the rebuilt container

Use a local, non-committed env file for secrets (for example
`/tmp/expressvpn-live.env`, mode `0600`), replacing placeholders with test
credentials:

```bash
CODE=replace-with-account-code
SERVER=smart
PROTOCOL=lightwaytcp
ALLOW_LAN=true
LAN_CIDR=192.168.55.0/24
METRICS_PROMETHEUS=on
METRICS_PORT=9797
METRICS_PATH=/metrics.cgi
CONTROL_SERVER=on
CONTROL_PORT=8000
SOCKS=on
SOCKS_PORT=1080
SOCKS_USER=replace-with-test-user
SOCKS_PASS=replace-with-test-password
```

Mount a writable session volume and a control auth config whose placeholder
credentials are test-only; keep the config outside the repository:

```bash
docker run --rm --name expressvpn-live \
  --env-file /tmp/expressvpn-live.env \
  --cap-add NET_ADMIN --cap-add SYS_PTRACE \
  --device /dev/net/tun \
  -v expressvpn-live-state:/opt/expressvpn/etc \
  -v /tmp/expressvpn-config.toml:/expressvpn/config.toml:ro \
  -p 1080:1080 -p 8000:8000 -p 9797:9797 \
  local/expressvpn:live
```

Wait for `expressvpnctl status` to report connected.

## Checks and non-secret evidence

Record each item as pass/fail with the observed non-secret output.

1. **Runtime/version and VPN connection**
   ```bash
   docker exec expressvpn-live uname -m
   docker exec expressvpn-live expressvpnctl --version
   docker exec expressvpn-live expressvpnctl status
   ```
   Expected: `Connected to ...`, expected architecture (`x86_64` or `aarch64`),
   ExpressVPN 14.4 series.

2. **SOCKS authenticated access and unauthenticated rejection**
   ```bash
   # Unauthenticated request must fail (authentication required).
   curl -sS --max-time 10 --socks5-hostname 127.0.0.1:1080 https://ipinfo.io/ip
   # Authenticated request must succeed through the VPN exit.
   curl -sS --max-time 10 --socks5-hostname 127.0.0.1:1080 \
     --proxy-user "$SOCKS_USER:$SOCKS_PASS" https://ipinfo.io/ip
   ```
   Expected: first command exits non-zero/rejects; second returns the ExpressVPN
   public IP (record IP or just "VPN exit IP returned"; do not record proxy
   credentials). Optionally verify `SOCKS_AUTH_ONCE=true` and `SOCKS_WHITELIST`
   bypass/caching behavior on trusted local addresses and note any caveats.

3. **Control API auth and status behavior**
   ```bash
   # Unauthenticated: expect 401 (or configured route denial) and JSON error.
   curl -sS -i http://127.0.0.1:8000/v1/status
   # Wrong credentials: expect 401 JSON.
   curl -sS -i -u admin:wrong-password http://127.0.0.1:8000/v1/status
   # Valid credentials from the mounted config: expect 200 JSON with connected=true.
   curl -sS -u admin:replace-with-configured-password http://127.0.0.1:8000/v1/status
   # API key role (if configured): expect 200 with X-API-Key.
   curl -sS -H "X-API-Key: replace-with-configured-api-key" http://127.0.0.1:8000/v1/status
   ```
   Expected: auth failures rejected with JSON and `401`/`403`; valid auth returns
   `200` JSON containing `connected`, `server`, `ip`, `status`. Also confirm a
   malformed request/JSON body returns `400` JSON and helper failure paths return
   JSON errors rather than an empty `200 OK`. Verify a separate instance with no
   `AUTH_CONFIG`/`CONTROL_AUTH_TYPE` fails closed with `500` JSON and that
   `CONTROL_AUTH_TYPE=none` is required for anonymous access (do not leave
   anonymous mode enabled in production).

4. **Metrics scrape**
   ```bash
   curl -sS http://127.0.0.1:9797/metrics.cgi | tee /tmp/metrics-1.txt
   # Wait a few seconds, then scrape again to observe rate metrics.
   sleep 5
   curl -sS http://127.0.0.1:9797/metrics.cgi | tee /tmp/metrics-2.txt
   grep -E 'expressvpn_connection_status|expressvpn_vpn_interface_up|expressvpn_network_rx_bytes_per_second|expressvpn_network_tx_bytes_per_second' /tmp/metrics-1.txt /tmp/metrics-2.txt
   ```
   Expected: `expressvpn_connection_status 1`, tunnel interface metrics present
   with the live `tun*` interface, `expressvpn_vpn_interface_up{interface="tun0"}`
   or equivalent `1` (note `operstate`/`carrier`/`flags` behavior), and non-zero
   or advancing byte counters/rates on active traffic. Record whether the primary
   `busybox httpd` path served `/metrics.cgi` and whether `/metrics` alias behavior
   matched the documented fallback behavior.

5. **Network Lock, LAN and DNS behavior as configured**
   ```bash
   docker exec expressvpn-live expressvpnctl get networklock
   docker exec expressvpn-live expressvpnctl get allowlan
   docker exec expressvpn-live ip route
   docker exec expressvpn-live cat /etc/resolv.conf
   ```
   Expected: matches `NETWORK=on`, `ALLOW_LAN=true`, `LAN_CIDR`/`WHITELIST_DNS`
   configuration and policy (no unintended traffic bypass). Record non-secret
   settings/status only. Note that `WHITELIST_DNS` manages IPv4 `iptables` rules
   only (no `ip6tables` rules). If you enable IPv6 or attach dependent
   containers with `--net=container:...`, verify the dependent container's
   `/etc/resolv.conf` and IPv6 egress/DNS leak behavior manually; this image
   does not guarantee IPv6 leak protection beyond documented assumptions.

6. **Stop/cleanup**
   ```bash
   docker stop expressvpn-live
   # Remove test volumes only if no longer needed; never delete user data without backup.
   ```

## Evidence record template

Use this non-secret template (post to Meta issue #440 when recording acceptance;
keep local copy otherwise):

```text
Date:
Host/OS/arch:            (e.g. Linux aarch64 / OrbStack arm64, kernel ...)
Image tag + digest:
ExpressVPN version:
Protocol:
Region/status:
VPN connection:          PASS/FAIL (expressvpnctl status output summary)
SOCKS auth success:      PASS/FAIL (VPN exit IP returned)
SOCKS unauth rejection:  PASS/FAIL (error/exit code)
Control API unauth:      PASS/FAIL (HTTP status + WWW-Authenticate/JSON)
Control API valid auth:  PASS/FAIL (HTTP 200 + connected true)
Control API API key:     PASS/FAIL (if configured)
Control API error JSON:  PASS/FAIL (malformed/invalid JSON status)
Metrics scrape:          PASS/FAIL (interface-up, rate metrics observed)
Metrics path/alias:      PASS/FAIL (which server served path; alias behavior)
Network Lock/LAN/DNS:    PASS/FAIL (configured behavior summary; IPv6/shared-netns if applicable)
Notes:                   (non-secret observations; no credentials/tokens)
```

Repeat on `linux/amd64` and `linux/arm64` when hardware is available and record
both non-secret evidence sets.
