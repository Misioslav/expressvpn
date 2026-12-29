# ExpressVPN

> WARNING: If you are upgrading from an earlier version of this container, read this README carefully, especially the section "Network Lock and LAN Access".

Container based on [polkaned/expressvpn](https://github.com/polkaned/dockerfiles/tree/master/expressvpn) with additional features and automation.

## Table of Contents

- [Features](#features)
- [Security fixes and migration notes](#security-fixes-and-migration-notes)
- [ARM64 support (experimental)](#arm64-support-experimental)
- [Quickstart (docker run)](#quickstart-docker-run)
- [Docker Compose](#docker-compose)
- [Configuration](#configuration)
- [Protocols](#protocols)
- [Network Lock and LAN Access](#network-lock-and-lan-access)
- [SOCKS5 Proxy](#socks5-proxy)
- [Control Server API](#control-server-api)
- [Prometheus Metrics](#prometheus-metrics)
- [Healthcheck](#healthcheck)
- [DNS Leak Check](#dns-leak-check)
- [Servers Available](#servers-available)
- [Troubleshooting](#troubleshooting)
- [Building](#building)
- [Download](#download)

## Features

- ExpressVPN 14.x CLI (`expressvpnctl`) with headless activation.
- Automatic activation via `CODE` and background mode enable.
- Protocol selection with validation.
- Network Lock support with optional LAN access and routed subnets.
- SOCKS5 proxy (microsocks) with auth and whitelist support.
- Prometheus metrics exporter with a configured absolute `.cgi` path (and a `/metrics` alias on the fallback server).
- Optional control server API to query status and control connections.
- Healthcheck with optional DDNS/IP validation and healthchecks.io support.
- DNS whitelist for custom resolvers.
- Built on `debian:trixie-slim` for `linux/amd64` and `linux/arm64` (experimental, 64-bit ARM only) with updated system packages.

## Security fixes and migration notes

This release hardens runtime behavior; review these changes before upgrading:

- **Control API fails closed:** enabling `CONTROL_SERVER=on` without a valid `AUTH_CONFIG` or `CONTROL_AUTH_TYPE` now returns a `500` JSON configuration error instead of allowing anonymous access. Anonymous access requires the explicit `CONTROL_AUTH_TYPE=none` opt-in (optionally scoped with `CONTROL_AUTH_ROUTES`). Malformed TOML, `roles = []`, unknown auth types and missing role credentials also fail closed. See [Control Server API](#control-server-api).
- **Control API request validation:** malformed requests or invalid JSON now return JSON `400` errors, oversized requests return `413`, unknown paths return `404`, unsupported methods return `405`, and helper failures return `500`/`502` JSON instead of crashing or returning an empty `200 OK`.
- **SOCKS validation and credential safety:** `SOCKS_AUTH_ONCE=true` and `SOCKS_WHITELIST` require both `SOCKS_USER` and `SOCKS_PASS`; setting only one credential or an invalid `SOCKS_PORT` stops startup with an error. When credentials are configured, `microsocks` is launched with `-0` argv scrubbing and its listener is health-checked and restarted on failure.
- **Healthcheck auth header:** an unset or empty `BEARER` no longer sends an `Authorization: Bearer` header to `ipinfo.io`; `HEALTHCHECK` notifications never include it.
- **Metrics lock recovery:** stale metrics locks are recovered safely and state is replaced atomically; the first scrape or a missing/corrupt state file starts counters and rates at `0`.
- **Build cleanup:** `expressbuild.sh` no longer runs a destructive system-wide prune; `CLEANUP` only removes the just-loaded image and/or prunes buildx cache as selected.

## ARM64 support (experimental)

> **Experimental:** `linux/arm64` support is new and waiting for user feedback and broader real-world testing.

ARM64 images are published under separate `-arm64` tags alongside the `linux/amd64` tags. Both architectures are available at the same time and neither tag set replaces or excludes the other.

| Platform | Current tags |
| :--- | :--- |
| `linux/amd64` | `misioslav/expressvpn:latest`, `misioslav/expressvpn:14.4.0.16799` |
| `linux/arm64` (experimental) | `misioslav/expressvpn:latest-arm64`, `misioslav/expressvpn:14.4.0.16799-arm64` |

- Docker Hub: [misioslav/expressvpn tags](https://hub.docker.com/r/misioslav/expressvpn/tags)
- Pull ARM64: `docker pull misioslav/expressvpn:latest-arm64` (or pin `misioslav/expressvpn:14.4.0.16799-arm64`)

Use the same `docker run` or Compose options as the `linux/amd64` image, replacing the image tag with `misioslav/expressvpn:latest-arm64` or `misioslav/expressvpn:14.4.0.16799-arm64`. The ARM64 image is 64-bit ARM only; 32-bit ARM (`armhf`/`linux/arm/v7`) is not supported because the upstream ExpressVPN and `cloudflare-speed-cli` payloads do not provide 32-bit ARM builds.

### What has been verified

- Live acceptance on a native ARM64 host (Apple Silicon / OrbStack `linux/arm64`, bridge networking) connected to `germany-berlin` with `lightwaytcp`, created `tun0`, and exited through an ExpressVPN Berlin IP while the host network stayed unchanged.
- The existing architecture-neutral `Dockerfile` and official upstream installer payloads are used for both architectures; no patched or self-hosted binaries are included.

### Known limitations and issues

- **Limited live testing:** the ARM64 live test was performed on one native ARM64 environment with `germany-berlin` and `lightwaytcp`. Other ARM64 boards/distributions, regions, protocols, LAN routing, metrics, control server, and SOCKS proxy combinations still need wider testing.
- **CI does not connect to ExpressVPN:** automated checks are credential-free and do not require `/dev/net/tun`, `NET_ADMIN`, or an ExpressVPN account; live VPN acceptance remains a manual test.
- **Unsupported:** 32-bit ARM (`armhf`/`linux/arm/v7`) is not supported.

Please report ARM64 results or problems on [GitHub issue #60](https://github.com/Misioslav/expressvpn/issues/60).

## Quickstart (docker run)

```bash
docker run \
  --env=CODE=code \
  --env=SERVER=smart \
  --cap-add=NET_ADMIN \
  --cap-add=SYS_PTRACE \
  --device=/dev/net/tun \
  --detach=true \
  --tty=true \
  --name=expressvpn \
  --publish 1080:1080 \
  --publish 8000:8000 \
  --publish 9797:9797 \
  --env=PROTOCOL=lightwayudp \
  --env=ALLOW_LAN=true \
  --env=LAN_CIDR=192.168.55.0/24 \
  --env=METRICS_PROMETHEUS=on \
  --env=CONTROL_SERVER=on \
  --env=SOCKS=off \
  misioslav/expressvpn \
  /bin/bash
```

Another container using the VPN network:

```bash
docker run \
  --name=example \
  --net=container:expressvpn \
  maintainer/example:version
```

## Docker Compose

```yaml
services:
  example:
    image: maintainer/example:version
    container_name: example
    network_mode: service:expressvpn
    depends_on:
      expressvpn:
        condition: service_healthy

  expressvpn:
    image: misioslav/expressvpn:latest
    container_name: expressvpn
    restart: unless-stopped
    ports:
      - 1080:1080 # socks5 (optional)
      - 8000:8000 # control server (optional)
      - 9797:9797 # metrics (optional)
    environment:
      - CODE=code
      - SERVER=smart
      - PROTOCOL=lightwayudp
      - ALLOW_LAN=true
      - LAN_CIDR=192.168.55.0/24
      - METRICS_PROMETHEUS=on
      - CONTROL_SERVER=on
      - SOCKS=off
      # Optional healthcheck/IP validation
      # - DDNS=yourDdnsDomain
      # - IP=yourStaticIp
      # - BEARER=ipInfoAccessToken
      # - HEALTHCHECK=healthchecks.ioId
      # Optional DNS whitelist
      # - WHITELIST_DNS=192.168.1.1,1.1.1.1
    cap_add:
      - NET_ADMIN
      - SYS_PTRACE
    devices:
      - /dev/net/tun
    stdin_open: true
    tty: true
    command: /bin/bash
```

> **Note:** `start.sh` now begins the supervision loop before honoring an overridden `command`, so any custom wrappers (DNS sync, routing scripts, etc.) can still run while the loop keeps reconnecting the VPN and exposing health failures when the tunnel stays down.

## Configuration

Environment variables (defaults shown):

| ENV | Description | Default |
| :--- | :--- | :---: |
| CODE | ExpressVPN activation code | code |
| SERVER | Region ID or `smart` | smart |
| PROTOCOL | VPN protocol | lightwayudp |
| CONNECTION_CHECK_INTERVAL | Seconds between supervision loop checks | 30 |
| RECONNECT_FAILURE_THRESHOLD | Consecutive reconnect failures before marking unhealthy | 3 |
| NETWORK | Network Lock (`on`/`off`) | on |
| ALLOW_LAN | Allow LAN access while Network Lock is on | true |
| LAN_CIDR | Comma-separated LAN CIDRs for return routes | (empty) |
| WHITELIST_DNS | Comma-separated DNS servers to allow via iptables | (empty) |
| DDNS | Domain to compare with ExpressVPN public IP for healthcheck | (empty) |
| IP | Static IP to compare with ExpressVPN public IP for healthcheck | (empty) |
| BEARER | ipinfo.io bearer token (healthcheck and `/v1/ip`) | (empty) |
| HEALTHCHECK | healthchecks.io UUID | (empty) |
| METRICS_PROMETHEUS | Enable metrics exporter (`on`/`off`) | off |
| METRICS_PORT | Metrics port | 9797 |
| METRICS_PATH | Metrics path (absolute and must end with `.cgi`; startup fails otherwise) | /metrics.cgi |
| METRICS_VPN_IF | Override automatic `tun0` / first `tun*` VPN interface detection | (auto) |
| CONTROL_SERVER | Enable control server (`on`/`off`) | off |
| CONTROL_IP | Control server bind IP | 0.0.0.0 |
| CONTROL_PORT | Control server port | 8000 |
| AUTH_CONFIG | Auth config file path | /expressvpn/config.toml |
| CONTROL_AUTH_TYPE | Fallback role auth type when `AUTH_CONFIG` is missing (`basic`, `api_key`, `none`; unset fails closed) | (unset) |
| CONTROL_AUTH_NAME | Fallback env role name | env-role |
| CONTROL_AUTH_USER | Fallback basic auth username | (empty) |
| CONTROL_AUTH_PASSWORD | Fallback basic auth password | (empty) |
| CONTROL_API_KEY | Fallback API key | (empty) |
| CONTROL_AUTH_ROUTES | Comma-separated `METHOD /path` allowlist for the fallback env role | * |
| CONTROL_MAX_REQUEST_LINE_BYTES | Maximum HTTP request-line size in bytes (control server) | 8192 |
| CONTROL_MAX_HEADER_BYTES | Maximum total HTTP header size in bytes (control server) | 32768 |
| CONTROL_MAX_HEADER_COUNT | Maximum HTTP header count (control server) | 100 |
| CONTROL_MAX_BODY_BYTES | Maximum HTTP request body size in bytes (control server) | 65536 |
| DNS_LEAK_TIMEOUT | DNS leak test timeout in seconds (control server) | 30 |
| CLOUDFLARE_SPEED_TIMEOUT | Speed test timeout in seconds (control server) | 120 |
| SOCKS | Enable SOCKS5 proxy (`on`/`off`) | off |
| SOCKS_IP | SOCKS bind IP | 0.0.0.0 |
| SOCKS_PORT | SOCKS port (1-65535; invalid values stop startup) | 1080 |
| SOCKS_USER | SOCKS username (leave empty or omit for no auth; legacy `NONE` is treated as empty) | (empty) |
| SOCKS_PASS | SOCKS password (leave empty or omit for no auth; legacy `NONE` is treated as empty) | (empty) |
| SOCKS_WHITELIST | Source IPs that bypass authentication entirely (not an allowlist; requires credentials) | (empty) |
| SOCKS_AUTH_ONCE | Cache auth per source IP (`true`/`false`; risky behind shared/NAT; requires credentials) | false |
| SOCKS_LOGS | Enable microsocks logs (`true`/`false`; `false` adds microsocks `-q`) | true |
| SOCKS_HEALTH_CHECK_INTERVAL | Seconds between SOCKS listener health probes | 5 |
| SOCKS_START_TIMEOUT | Seconds to wait for the SOCKS listener at startup | 3 |

Advanced runtime tuning (optional): `DESIRED_STATE_FILE` (default `/tmp/expressvpn/desired-state.json`, shared supervisor/control-server desired-state file), `CONNECT_TIMEOUT` (30 seconds), `SERVICE_RESTART_BACKOFF_BASE` (0.5 seconds), `SERVICE_RESTART_MAX_BACKOFF` (15 seconds), `SERVICE_FAILURE_THRESHOLD` (3), `SERVICE_STABLE_UPTIME` (30 seconds), and `SHUTDOWN_TIMEOUT` (5 seconds).

### Supervision failure flag

The supervision loop writes `/tmp/expressvpn/reconnect-failure.flag` when
`RECONNECT_FAILURE_THRESHOLD` consecutive reconnect attempts fail. The
built-in healthcheck reads that flag and reports `/fail`, which makes Docker
mark the container as unhealthy until the VPN reconnects and clears the flag.

## Protocols

Supported values for `PROTOCOL`:

- auto
- lightwayudp (default)
- lightwaytcp
- openvpnudp
- openvpntcp
- wireguard

## Network Lock and LAN Access

- Network Lock is enabled by default (`NETWORK=on`).
- If your kernel does not support Network Lock (minimum 4.9), it will be disabled at runtime.
- Network Lock is applied only after the VPN has connected; it is kept off during the initial connect because it can block the handshake after a restart.
- `ALLOW_LAN=true` lets LAN traffic through while Network Lock is on.
- Set `LAN_CIDR` (comma-separated) to add return routes for your LAN subnets.

## SOCKS5 Proxy

Enable the SOCKS5 proxy with:

- `SOCKS=on`
- Optional auth: set both `SOCKS_USER` and `SOCKS_PASS`
- Optional whitelist: `SOCKS_WHITELIST=ip1,ip2`
- Optional cache: `SOCKS_AUTH_ONCE=true`

Access-model notes:

- `SOCKS_WHITELIST` lists source IPs that **bypass authentication**; it is not an allowlist and does not restrict other clients. It requires both `SOCKS_USER` and `SOCKS_PASS` to be configured.
- `SOCKS_AUTH_ONCE=true` caches successful authentication per source IP. This is risky behind shared or NAT addresses because other clients using the same source IP can be treated as authenticated. It also requires both `SOCKS_USER` and `SOCKS_PASS`.
- The default bind address `SOCKS_IP=0.0.0.0` is reachable from any network interface where the port is published or shared (for example a Docker bridge). Restrict exposure by setting `SOCKS_IP` to a specific interface address or by limiting published ports.
- When credentials are configured, microsocks is started with argv scrubbing (`-0`) so the password is not visible in process arguments, and the runtime does not write SOCKS credentials to logs, metrics or state files.
- Startup validation rejects half-configured credentials (`SOCKS_USER` without `SOCKS_PASS` or vice versa), `SOCKS_AUTH_ONCE=true` or `SOCKS_WHITELIST` without credentials, and `SOCKS_PORT` values outside `1-65535`. Legacy `SOCKS_USER`/`SOCKS_PASS` values equal to `NONE` are treated as empty.
- The listener is health-checked every `SOCKS_HEALTH_CHECK_INTERVAL` seconds; an unresponsive listener is terminated and restarted with backoff. Startup waits up to `SOCKS_START_TIMEOUT` seconds for the listener to accept connections.

## Control Server API

Enable the control API with:

- `CONTROL_SERVER=on`
- `CONTROL_IP=0.0.0.0`
- `CONTROL_PORT=8000`

### Endpoints

| Method | Path | Description |
| :--- | :--- | :--- |
| GET | /v1/status | Connection status, server, IP |
| GET | /v1/vpn/status | VPN status (`running`/`stopped`) |
| GET | /v1/vpn/settings | VPN settings (protocol, region, allow_lan) |
| POST | /v1/vpn/settings | Update VPN settings (protocol, region, allow_lan) |
| GET | /v1/servers | List available regions |
| GET | /v1/ip | Public IP info (uses `BEARER` if set) |
| GET | /v1/publicip/ip | Public IP (`{"public_ip":"x.x.x.x"}`) |
| GET | /v1/dns | Resolver info and `/etc/resolv.conf` |
| GET | /v1/dns/status | DNS status (`running`/`stopped`) |
| GET | /v1/dnsleak | DNS leak test result |
| GET | /v1/speedtest | Cloudflare speed test (`cloudflare-speed-cli --json`) |
| GET | /v1/health | API health check |
| POST | /v1/connect | Connect to server (JSON: `{ "server": "smart" }`) |
| POST | /v1/disconnect | Disconnect from VPN |

The speed test endpoint uses `cloudflare-speed-cli` by kavehtehrani:
https://github.com/kavehtehrani/cloudflare-speed-cli

The DNS leak test script is using:
https://github.com/macvk/dnsleaktest

### Request and error behavior

All responses use `Content-Type: application/json`. Request parsing is strict and bounded:

- Header names are matched case-insensitively. `Content-Length` must be a single non-negative integer; malformed, negative, duplicate or `Transfer-Encoding` requests are rejected.
- Request line, header bytes, header count and body size are limited by the `CONTROL_MAX_*` variables above. Oversized requests return `413` JSON; malformed requests return `400` JSON without crashing the handler.
- Unknown paths return `404` JSON; known paths with an unsupported method return `405` JSON.
- Handler or helper failures (invalid DNS leak output, speed-test failure, missing binaries, invalid JSON bodies or subprocess failures) return a JSON error with an appropriate `400`/`500`/`502` status, never an empty `200 OK`.
- `POST /v1/vpn/settings` accepts `protocol`, `region` and `allow_lan` (`true`/`false` or strings `"true"`/`"false"`) and returns the applied fields. Connect, disconnect and settings updates persist a locked desired-state file shared with the supervisor so reconnects follow the latest request.

### Authentication

Mount a TOML file at `/expressvpn/config.toml` (or change `AUTH_CONFIG`). Example file: [`example/config.toml.example`](example/config.toml.example).

```toml
[[roles]]
name = "admin"
routes = ["GET /v1/status", "GET /v1/vpn/status", "GET /v1/vpn/settings", "POST /v1/vpn/settings", "GET /v1/servers", "GET /v1/ip", "GET /v1/publicip/ip", "GET /v1/dns", "GET /v1/dns/status", "GET /v1/dnsleak", "GET /v1/speedtest", "GET /v1/health", "POST /v1/connect", "POST /v1/disconnect"]
auth = "basic"
username = "admin"
password = "changeme"

[[roles]]
name = "api_user"
routes = ["GET /v1/status", "POST /v1/connect", "POST /v1/disconnect"]
auth = "apikey"
apikey = "your-secret-api-key"

# Explicit anonymous access (opt-in; only use on trusted networks):
# [[roles]]
# name = "anonymous"
# routes = ["GET /v1/health"]
# auth = "none"
```

If the config file is missing, a single role can be defined via environment variables:

- `CONTROL_AUTH_TYPE` (`basic`, `api_key`, or `none`)
- `CONTROL_AUTH_NAME`
- `CONTROL_AUTH_USER`
- `CONTROL_AUTH_PASSWORD`
- `CONTROL_API_KEY`
- `CONTROL_AUTH_ROUTES` (comma-separated `METHOD /path`, default `*`)

Authentication fails closed by default:

- When `AUTH_CONFIG` is missing and `CONTROL_AUTH_TYPE` is unset, the control API refuses requests with a `500` JSON configuration error instead of allowing anonymous access.
- **Breaking security migration:** anonymous access now requires the explicit `CONTROL_AUTH_TYPE=none` setting (with optional `CONTROL_AUTH_ROUTES` scope). If you previously enabled `CONTROL_SERVER=on` without auth config or credentials, mount a valid `config.toml` or set `CONTROL_AUTH_TYPE=none` explicitly.
- Malformed or invalid auth configuration, an empty `roles` list, unknown auth types, and missing credentials for the selected auth type fail closed with a clear log message and a `500` JSON `Authentication configuration invalid` response. The config file is re-read per request, so reloading an invalid/empty config never opens access.
- Use `auth = "basic"` (with `username`/`password`), `auth = "api_key"` or `"apikey"` (with `api_key`/`apikey`), or `auth = "none"` in TOML roles. Route allowlists remain `METHOD /path` entries or `*`; an empty `routes` list allows all routes for that role.
- Env roles validate the same way: `CONTROL_AUTH_TYPE=basic` requires `CONTROL_AUTH_USER` and `CONTROL_AUTH_PASSWORD`; `api_key` requires `CONTROL_API_KEY`; `none` requires no credentials.
- Passwords, API keys and authorization headers are never written to request logs.
- Auth failures return `401` with `WWW-Authenticate: Basic realm="ExpressVPN"` when a basic role matches the route, `403` when no configured role permits the route, and `500` JSON when the configuration is missing or invalid.

Example request:

```bash
curl -u admin:changeme http://localhost:8000/v1/status
```

For API key auth, send the key with `X-API-Key` or `Authorization: Bearer`:

```bash
curl -H "X-API-Key: your-secret-api-key" http://localhost:8000/v1/status
curl -H "Authorization: Bearer your-secret-api-key" http://localhost:8000/v1/status
```

### Example usage

Update VPN settings:

```bash
curl -X POST http://localhost:8000/v1/vpn/settings \
  -H "Content-Type: application/json" \
  -u admin:changeme \
  -d '{"protocol":"lightwayudp","region":"smart","allow_lan":true}'
```

Connect to a region:

```bash
curl -X POST http://localhost:8000/v1/connect \
  -H "Content-Type: application/json" \
  -u admin:changeme \
  -d '{"server":"germany-frankfurt-1"}'
```

Disconnect:

```bash
curl -X POST http://localhost:8000/v1/disconnect \
  -u admin:changeme
```

## Prometheus Metrics

Enable metrics with:

- `METRICS_PROMETHEUS=on`
- `METRICS_PORT=9797`
- `METRICS_PATH=/metrics.cgi` (absolute and must end with `.cgi`)
- `METRICS_VPN_IF` (optional; overrides automatic `tun0` / first `tun*` interface detection)

`METRICS_PATH` must be an absolute path ending in `.cgi` (default `/metrics.cgi`);
startup fails with a clear error otherwise. The primary `busybox httpd` server
serves the configured path. If `httpd` cannot bind or start, the `socat` fallback
server serves the configured path and also accepts `/metrics` (optionally with a
query string) as an alias. Both servers return `405` for non-GET requests and
`404` for unknown paths.

Scrape state is stored atomically in `/tmp/expressvpn-metrics.state` and
serialized with `/tmp/expressvpn-metrics.lock`; stale locks from dead owners (or
older than 30 seconds) are recovered safely, and concurrent scrapes do not
corrupt state. `expressvpn_network_rx_bytes_per_second` and
`expressvpn_network_tx_bytes_per_second` are computed between consecutive
successful scrapes that update state (byte delta divided by elapsed whole
seconds, two decimal places). The first scrape, or a missing/corrupt state file,
reports rates as `0`.

`expressvpn_vpn_interface_up` uses standard Linux sysfs signals: it is `1` when
`operstate` is `up`, or when `operstate` is `unknown`/missing and `carrier` is
`1` (or `flags` has `IFF_UP` and carrier is not `0`). Linux TUN devices often
report `operstate` as `unknown` while operational; live tunnel observation is
deferred to manual acceptance. When no VPN interface is detected, the exporter
emits `expressvpn_vpn_interface_info{interface=""} 0`,
`expressvpn_vpn_interface_up{interface=""} 0` and
`expressvpn_vpn_interface_mtu_bytes{interface=""} 0` instead of the full interface
metric set.

### Exported metrics

- `expressvpn_connection_status` (0/1)
- `expressvpn_connection_state{state}`
- `expressvpn_connection_uptime_seconds`
- `expressvpn_last_state_change_timestamp_seconds`
- `expressvpn_state_changes_total`
- `expressvpn_connect_attempts_total`
- `expressvpn_connect_failures_total`
- `expressvpn_connection_info{server,connected_server,protocol,network_lock}`
- `expressvpn_vpn_ip_info{ip}`
- `expressvpn_public_ip_info{ip}`
- `expressvpn_vpn_interface_info{interface}`
- `expressvpn_vpn_interface_up{interface}`
- `expressvpn_vpn_interface_mtu_bytes{interface}`
- `expressvpn_network_rx_bytes_total{interface}`
- `expressvpn_network_tx_bytes_total{interface}`
- `expressvpn_network_rx_bytes_per_second{interface}`
- `expressvpn_network_tx_bytes_per_second{interface}`
- `expressvpn_network_rx_packets_total{interface}`
- `expressvpn_network_tx_packets_total{interface}`
- `expressvpn_network_rx_errors_total{interface}`
- `expressvpn_network_tx_errors_total{interface}`
- `expressvpn_network_rx_dropped_total{interface}`
- `expressvpn_network_tx_dropped_total{interface}`

### Prometheus scrape config example

```yaml
scrape_configs:
  - job_name: expressvpn
    metrics_path: /metrics.cgi
    static_configs:
      - targets: ["expressvpn:9797"]
```

### Grafana dashboard

An example Grafana dashboard is provided at [`example/expressvpn-grafana-dashboard.json`](example/expressvpn-grafana-dashboard.json).
Import it in Grafana and select your Prometheus datasource to view all exported metrics.

## Healthcheck

The Docker `HEALTHCHECK` runs every 2 minutes (30-second start period, 10-second
timeout, 3 retries) by invoking `files/healthcheck.sh`.

- If `/tmp/expressvpn/reconnect-failure.flag` exists (written by the supervisor
  after `RECONNECT_FAILURE_THRESHOLD` consecutive reconnect failures), the
  healthcheck notifies `/fail` when `HEALTHCHECK` is set and exits `1`.
- Set `DDNS` or `IP` to compare your public address against the ExpressVPN public
  IP (`https://ipinfo.io`). `DDNS` takes precedence over `IP`; if `DDNS` is set
  but empty or cannot be resolved, the healthcheck fails.
- Optional `BEARER` (ipinfo.io token) is sent as `Authorization: Bearer` to
  `ipinfo.io` only. An unset or empty `BEARER` omits the Authorization header
  entirely, and healthchecks.io notifications never include it.
- If the resolved `DDNS`/`IP` matches the ExpressVPN public IP, the healthcheck
  notifies `/fail`, disconnects and reconnects to `${SERVER:-smart}`, and exits
  `1`.
- Optional `HEALTHCHECK` is a healthchecks.io ping UUID; success pings
  `https://hc-ping.com/<uuid>` and failures ping `/fail`. When unset, no
  healthchecks.io requests are made.
- If `DDNS` is unset and `IP` is unset or empty, the healthcheck exits `0`
  without external network or `expressvpnctl` calls.

## DNS Leak Check

To avoid DNS leaks, update dependent containers to use the `resolv.conf` from this container after connect.

Run the DNS leak test inside the container:

```bash
curl -s https://raw.githubusercontent.com/macvk/dnsleaktest/refs/heads/master/dnsleaktest.sh | docker exec -i expressvpn bash -s
```

## Servers Available

Set `SERVER=smart` or an ExpressVPN region ID.
On startup with `SERVER=smart`, the container waits briefly for the smart location
to refresh before connecting, so the first connection aligns with the latest smart region.
Unnumbered IDs are retried with `-1`, so values like `usa-new-york` can resolve to
`usa-new-york-1`.
List regions from inside the container:

```bash
expressvpnctl get regions
```

### Persisting the login session

`CODE` is only used for the first login. The account session lives in `/opt/expressvpn/etc`; mount a named volume there (`expressvpn-state:/opt/expressvpn/etc`) so recreating the container does not lose it. Login tokens are temporary, so a recreated container without this volume may fail to log in again (`ApiUnauthorizedError`). When the session is already present the startup log shows `Already logged in; skipping activation.` and background mode is still enabled.

## Troubleshooting

### VPN stuck reconnecting on Fedora (missing `tun0`)

On Fedora hosts the container may loop with `VPN down (missing tun0 or not connected)` even though the `/dev/net/tun` device is mapped correctly.
This happens because the host kernel does not automatically create the `tun0` interface.

**Solution:** create a persistent `tun0` on the host before starting the container:

```bash
sudo tunctl -t tun0
```

Install `tunctl` if it is not present (`dnf install tunctl` or the `usermode-tools` / `tun` package for your Fedora version), then re-run the command and start the container.

> See [issue #59](https://github.com/Misioslav/expressvpn/issues/59) for the original report.

## Building

Supported platforms are `linux/amd64` and `linux/arm64` (64-bit ARM only; 32-bit ARM/`armhf` is not supported, matching the upstream ExpressVPN and `cloudflare-speed-cli` payloads). Upstream ExpressVPN supports 64-bit Raspberry Pi OS Bookworm and above, 64-bit Debian 12+ and other 64-bit ARM Linux hosts.

`expressbuild.sh` loads one local image for the host architecture by default:

```bash
./expressbuild.sh 14.4.0.16799 test-repo
```

Choose a local platform explicitly with `PLATFORMS` or the optional fifth argument:

```bash
./expressbuild.sh 14.4.0.16799 test-repo latest load linux/arm64
PLATFORMS=linux/amd64 ./expressbuild.sh 14.4.0.16799 test-repo latest load
```

Push the `linux/amd64` image (the default for `push`; this keeps the existing `latest` and version tags):

```bash
./expressbuild.sh 14.4.0.16799 test-repo latest push
./expressbuild.sh 14.4.0.16799 test-repo 14.4.0.16799 push
```

Push the separate `linux/arm64` image under its own `-arm64` tags:

```bash
PLATFORMS=linux/arm64 ./expressbuild.sh 14.4.0.16799 test-repo latest-arm64 push
PLATFORMS=linux/arm64 ./expressbuild.sh 14.4.0.16799 test-repo 14.4.0.16799-arm64 push
```

Both architecture tag sets coexist in the registry; publishing one does not overwrite the other. `PLATFORMS` and the fifth argument work for `push`; the fifth argument takes precedence. `load` accepts only one platform. `CLEANUP` controls optional post-build cleanup: `none` (default), `image` (remove the just-loaded local image), `cache` (prune buildx cache only), or `all` (both); it never runs a system-wide prune or removes volumes. Explicitly requesting both platforms builds one multi-architecture manifest under a single tag instead:

```bash
PLATFORMS=linux/amd64,linux/arm64 ./expressbuild.sh 14.4.0.16799 test-repo latest push
```

The active Docker buildx builder must support every requested platform. On x86_64 hosts that need to build/test ARM64 locally, install QEMU/binfmt and use a `docker-container` builder:

```bash
docker run --privileged --rm tonistiigi/binfmt --install arm64
docker buildx create --name multiarch --driver docker-container --use --bootstrap
docker buildx build --platform linux/arm64 -t local/expressvpn:arm64 --load .
bash scripts/smoke-test.sh local/expressvpn:arm64 linux/arm64
```

The same smoke test runs on CI for `linux/amd64` (native `ubuntu-latest`) and `linux/arm64` (native `ubuntu-24.04-arm`). `scripts/smoke-test.sh <image> <platform> [expressvpn-version]` checks the exact ExpressVPN version when supplied (or via `EXPRESSVPN_VERSION`) and otherwise expects the `14.4` series. It does not need an ExpressVPN account or a TUN device; a live VPN connection still requires a real account, `/dev/net/tun` and `NET_ADMIN`. For the manual live acceptance steps and non-secret evidence template, see [`docs/live-acceptance.md`](docs/live-acceptance.md).

If the native `ubuntu-24.04-arm` runner is unavailable (for example in a fork), run the ARM64 job on `ubuntu-latest` with QEMU enabled (`docker/setup-qemu-action@v3` with `platforms: arm64`) before the same build and smoke-test commands.

## Download

```bash
docker pull misioslav/expressvpn
```

For the experimental ARM64 image:

```bash
docker pull misioslav/expressvpn:latest-arm64
docker pull misioslav/expressvpn:14.4.0.16799-arm64
```
