# ExpressVPN

Containerized ExpressVPN client with a supervised runtime, optional SOCKS5 proxy, Prometheus metrics, a hardened control API and healthcheck integration. Based on [polkaned/expressvpn](https://github.com/polkaned/dockerfiles/tree/master/expressvpn).

> **Upgrading?** Read [Migration notes](#migration-notes) before replacing an existing container.

## Features

- ExpressVPN `14.4.2.17606` Linux client (`expressvpnctl`) with headless activation.
- Python 3 standard-library supervisor for startup, VPN reconnection, child-service health and graceful shutdown.
- Protocol selection with validation and unnumbered-region fallback (`usa-new-york` → `usa-new-york-1`).
- Network Lock with optional LAN access, routed LAN CIDRs and DNS resolver whitelisting.
- Optional SOCKS5 proxy (pinned `microsocks`) with authentication, whitelist, argv scrubbing and listener health checks.
- Optional control API with fail-closed authentication, bounded HTTP parsing and a shared desired-state file.
- Optional Prometheus metrics endpoint with atomic scrape state and rate calculation.
- Healthcheck with optional DDNS/static-IP comparison and healthchecks.io notifications.
- Built on `debian:trixie-slim` for `linux/amd64` and experimental `linux/arm64`.

## Migration notes

- **Control API authentication is required.** `CONTROL_SERVER=on` without a valid `AUTH_CONFIG` or `CONTROL_AUTH_TYPE` fails closed with `500` JSON configuration errors. Anonymous access requires the explicit `CONTROL_AUTH_TYPE=none` opt-in or an `auth = "none"` TOML role, scoped with `routes` (or explicit `routes = ["*"]` / `CONTROL_AUTH_ROUTES="*"`).
- **Role routes are explicit.** Omitting `routes` or setting `routes = []` in a TOML role—or leaving `CONTROL_AUTH_ROUTES` unset or empty—denies all routes with `403` JSON. Set `routes = ["*"]` (or `CONTROL_AUTH_ROUTES="*"`) or list the exact `"METHOD /path"` entries needed.
- **SOCKS5 configuration is validated at startup.** Half-configured credentials, `SOCKS_AUTH_ONCE=true` or `SOCKS_WHITELIST` without credentials, and invalid `SOCKS_PORT` values stop startup.
- **Healthcheck is report-only.** On a public IP match, invalid/cross-family IP response, `reconnect-failure.flag`, or a fresh unhealthy `/tmp/expressvpn/service-health.json` snapshot, the healthcheck notifies `/fail` when `HEALTHCHECK` is set and exits `1` without calling `expressvpnctl` or writing state files. External calls are bounded by a 25-second budget and comparisons are same-family (IPv4 or IPv6).
- **`CLEANUP` is scoped.** `CLEANUP` only removes the just-loaded image and/or prunes buildx cache when selected; it never performs a system-wide prune or removes volumes.

## Images and architectures

| Platform | Tags |
| :--- | :--- |
| `linux/amd64` | `misioslav/expressvpn:latest`, `misioslav/expressvpn:14.4.2.17606` |
| `linux/arm64` (experimental) | `misioslav/expressvpn:latest-arm64`, `misioslav/expressvpn:14.4.2.17606-arm64` |

Both architectures use the same `Dockerfile` and official upstream ExpressVPN and `cloudflare-speed-cli` payloads. Tag sets are independent: publishing ARM64 does not replace amd64 tags. Only 64-bit ARM is supported; 32-bit ARM (`armhf` / `linux/arm/v7`) is not, because upstream provides no such binaries.

- Docker Hub tags: <https://hub.docker.com/r/misioslav/expressvpn/tags>
- ARM64 feedback: [GitHub issue #60](https://github.com/Misioslav/expressvpn/issues/60)

## Quick start

The container needs `NET_ADMIN`, `SYS_PTRACE` and `/dev/net/tun`. It does not require `--privileged`.

```bash
docker run -d \
  --name=expressvpn \
  --restart=unless-stopped \
  --cap-add=NET_ADMIN \
  --cap-add=SYS_PTRACE \
  --device=/dev/net/tun \
  --env=CODE=replace-with-activation-code \
  --env=SERVER=smart \
  --env=PROTOCOL=lightwayudp \
  --env=ALLOW_LAN=true \
  --env=LAN_CIDR=192.0.2.0/24 \
  --env=METRICS_PROMETHEUS=on \
  --env=CONTROL_SERVER=on \
  -v expressvpn-state:/opt/expressvpn/etc \
  -v /path/to/config.toml:/expressvpn/config.toml:ro \
  -p 1080:1080 \
  -p 8000:8000 \
  -p 9797:9797 \
  misioslav/expressvpn:latest
```

- Mount `/opt/expressvpn/etc` as a named volume to keep the account session across recreation.
- Mount the control API auth config at `/expressvpn/config.toml` (or change `AUTH_CONFIG`) when `CONTROL_SERVER=on`. Without it the API returns `500` unless `CONTROL_AUTH_TYPE=none` is set explicitly.
- Ports are optional. Inbound TCP rules for enabled metrics and control ports are added automatically inside the container; they do not allow traffic arriving on a tunnel interface.
- Built-in auxiliary services use plain HTTP or SOCKS5 without TLS and default to `0.0.0.0`. Restrict bind addresses (`CONTROL_IP`, `SOCKS_IP`, `METRICS_IP`) and host publishing (for example `-p 127.0.0.1:8000:8000`); use an external TLS-terminating reverse proxy on untrusted networks.

### Docker Compose

```yaml
services:
  expressvpn:
    image: misioslav/expressvpn:latest
    container_name: expressvpn
    restart: unless-stopped
    ports:
      - 1080:1080 # SOCKS5 (optional)
      - 8000:8000 # control API (optional)
      - 9797:9797 # metrics (optional)
    environment:
      - CODE=replace-with-activation-code
      - SERVER=smart
      - PROTOCOL=lightwayudp
      - ALLOW_LAN=true
      - LAN_CIDR=192.0.2.0/24
      - METRICS_PROMETHEUS=on
      - CONTROL_SERVER=on
      # - WHITELIST_DNS=192.0.2.53,1.1.1.1
      # - DDNS=your.example.com
      # - IP=203.0.113.10
      # - BEARER=replace-with-ipinfo-token
      # - HEALTHCHECK=replace-with-healthchecks-io-uuid
    volumes:
      - expressvpn-state:/opt/expressvpn/etc
      - ./config.toml:/expressvpn/config.toml:ro
    cap_add:
      - NET_ADMIN
      - SYS_PTRACE
    devices:
      - /dev/net/tun

volumes:
  expressvpn-state:
```

### Shared network namespace

```bash
docker run --name=example --net=container:expressvpn maintainer/example:version
```

Dependent containers share the VPN network namespace, not its `/etc/resolv.conf` lifecycle; they must be configured to use this container's resolver from `/etc/resolv.conf` after the VPN connects. See [IPv6 and shared network namespace scope](#ipv6-and-shared-network-namespace-scope).

## Configuration

### Environment variables

Defaults match the `Dockerfile` or the runtime fallback when unset.

| ENV | Description | Default |
| :--- | :--- | :---: |
| `CODE` | ExpressVPN activation code; only needed for the first login | `code` |
| `CODE_FILE` | File containing the activation code; preferred over `CODE` | `/run/secrets/expressvpn_code` if present |
| `SERVER` | ExpressVPN region ID or `smart` | `smart` |
| `PROTOCOL` | `auto`, `lightwayudp`, `lightwaytcp`, `openvpnudp`, `openvpntcp` or `wireguard` | `lightwayudp` |
| `NETWORK` | Network Lock mode (`on`/`off`; other values pass to `expressvpnctl set networklock`) | `on` |
| `ALLOW_LAN` | Allow LAN traffic while Network Lock is active | `true` |
| `LAN_CIDR` | Comma-separated LAN CIDRs for return routes via the default gateway | (empty) |
| `WHITELIST_DNS` | Comma-separated IPv4 DNS servers allowed through `iptables` on UDP/TCP port 53 (IPv6 not managed) | (empty) |
| `CONNECTION_CHECK_INTERVAL` | Seconds between connection checks | `30` |
| `RECONNECT_FAILURE_THRESHOLD` | Consecutive reconnect failures before writing the failure flag | `3` |
| `TUNNEL_VALIDATION_ATTEMPTS` | Connect attempts before a tunnel is declared failed (`1`-`10`) | `2` |
| `DDNS` | Domain to resolve and compare with the ExpressVPN public IP | (unset) |
| `IP` | Static IP to compare with the ExpressVPN public IP | (unset) |
| `BEARER` | ipinfo.io token used by the healthcheck and `/v1/ip` | (empty) |
| `HEALTHCHECK` | healthchecks.io ping UUID | (empty) |
| `METRICS_PROMETHEUS` | Enable metrics server (`on`/`off`) | `off` |
| `METRICS_IP` | Metrics bind address (IPv4 or IPv6 literal, plain HTTP) | `0.0.0.0` |
| `METRICS_PORT` | Metrics listen port | `9797` |
| `METRICS_PATH` | Metrics path; must be an absolute path ending in `.cgi` (no `..`, `.`, empty segments, `?`, `#`, `\` or control characters) | `/metrics.cgi` |
| `METRICS_VPN_IF` | Override automatic `tun*` / `wg*` interface detection | (auto) |
| `CONTROL_SERVER` | Enable control API (`on`/`off`) | `off` |
| `CONTROL_IP` | Control API bind address (plain HTTP) | `0.0.0.0` |
| `CONTROL_PORT` | Control API port | `8000` |
| `CONTROL_HEALTH_CHECK_INTERVAL` | Seconds between control API listener health probes | `5` |
| `AUTH_CONFIG` | TOML auth config path | `/expressvpn/config.toml` |
| `CONTROL_AUTH_TYPE` | Fallback env auth type when `AUTH_CONFIG` is missing: `basic`, `api_key` or `none`; unset fails closed | (unset) |
| `CONTROL_AUTH_NAME` | Fallback env role name | `env-role` |
| `CONTROL_AUTH_USER` | Fallback basic auth username | (empty) |
| `CONTROL_AUTH_PASSWORD` | Fallback basic auth password | (empty) |
| `CONTROL_API_KEY` | Fallback API key | (empty) |
| `CONTROL_AUTH_ROUTES` | Fallback route allowlist: comma-separated `METHOD /path` entries or `*`; unset/empty denies all routes | (empty) |
| `CONTROL_MAX_REQUEST_LINE_BYTES` | Maximum HTTP request-line size | `8192` |
| `CONTROL_MAX_HEADER_BYTES` | Maximum total HTTP header size | `32768` |
| `CONTROL_MAX_HEADER_COUNT` | Maximum HTTP header count | `100` |
| `CONTROL_MAX_BODY_BYTES` | Maximum HTTP request body size | `65536` |
| `DNS_LEAK_TIMEOUT` | DNS leak test timeout in seconds | `30` |
| `CLOUDFLARE_SPEED_TIMEOUT` | Speed test timeout in seconds | `120` |
| `SOCKS` | Enable SOCKS5 proxy (`on`/`off`) | `off` |
| `SOCKS_IP` | SOCKS bind address (plain SOCKS5) | `0.0.0.0` |
| `SOCKS_PORT` | SOCKS port (`1`-`65535`) | `1080` |
| `SOCKS_USER` | SOCKS username; legacy `NONE` is treated as empty | (empty) |
| `SOCKS_PASS` | SOCKS password; legacy `NONE` is treated as empty | (empty) |
| `SOCKS_WHITELIST` | Source IPs that bypass SOCKS auth (requires credentials) | (empty) |
| `SOCKS_AUTH_ONCE` | Cache successful SOCKS auth per source IP (`true`/`false`; requires credentials) | `false` |
| `SOCKS_LOGS` | Enable microsocks logs (`false` adds `-q`) | `true` |
| `SOCKS_HEALTH_CHECK_INTERVAL` | Seconds between SOCKS listener health probes | `5` |
| `SOCKS_START_TIMEOUT` | Seconds to wait for the SOCKS listener during startup | `3` |

Unsupported `PROTOCOL` values stop startup with a clear log message.

## Network Lock, LAN access and DNS whitelist

- Network Lock stays off during the initial handshake because it can block the connection after a restart. After a confirmed connection (and on reconnect), `NETWORK=on` maps to `true` (disabled on kernels older than Linux 4.9 with a log message), `off` maps to `false`, and other values pass through to `expressvpnctl set networklock`.
- `ALLOW_LAN=true` allows LAN traffic while Network Lock is active.
- `LAN_CIDR` adds return routes for each listed CIDR through the default gateway and interface.
- `WHITELIST_DNS` adds idempotent IPv4 `iptables` `ACCEPT` rules for UDP and TCP port 53 to IPv4 resolvers in chain `xvpn_dns_ip_exceptions` at `OUTPUT` position 1. IPv6 addresses are skipped with a log message; `ip6tables` is not managed.

All three rule sets are reapplied after reconnects without duplicate rules or routes.

**Inbound rules:** when metrics or control is enabled, its TCP port is accepted in IPv4 chain `xvpn_inbound` at `INPUT` position 1. The chain returns traffic from `tun*` and `wg*` interfaces before any accept rule, so these rules never allow connections arriving through the tunnel; they do not drop such connections either. SOCKS5 is not covered.

**Tunnel validation:** a connection counts as up only when the client reports `Connected` and a `tun*` or `wg*` interface exists. After a connect or reconnect the supervisor waits up to `CONNECT_TIMEOUT` seconds for both, then disconnects and retries up to `TUNNEL_VALIDATION_ATTEMPTS` attempts. A failed reconnect counts once towards `RECONNECT_FAILURE_THRESHOLD`. Disconnecting between attempts can lift Network Lock until the next connection.

### IPv6 and shared network namespace scope

- **IPv4 DNS whitelist only:** `WHITELIST_DNS` manages IPv4 `iptables` rules only (UDP/TCP port 53). IPv6 DNS whitelisting is not managed or guaranteed, and this runtime does not configure `ip6tables`.
- **Shared network namespace resolver requirement:** dependent containers using `--net=container:expressvpn` or `network_mode: service:expressvpn` share this container's network namespace, not its `/etc/resolv.conf` lifecycle. They must be configured to use this container's resolver from `/etc/resolv.conf` after the VPN connects.
- **IPv6 leak-protection boundary:** this image makes no IPv6 leak-protection guarantee beyond the ExpressVPN daemon's behavior and host/container network configuration. Verify IPv6 egress and DNS behavior manually or disable IPv6 on the container network.

## SOCKS5 proxy

Enable with `SOCKS=on`. `SOCKS_IP` (default `0.0.0.0`) and `SOCKS_PORT` (default `1080`) set the listener. Authentication requires both `SOCKS_USER` and `SOCKS_PASS`. `SOCKS_WHITELIST=ip1,ip2` lets listed source IPs bypass auth (it is not an allowlist); `SOCKS_AUTH_ONCE=true` caches auth per source IP (risky behind shared/NAT addresses); `SOCKS_LOGS=false` passes `-q`.

- Half-configured credentials, `SOCKS_AUTH_ONCE=true` or `SOCKS_WHITELIST` without credentials, and `SOCKS_PORT` outside `1-65535` stop startup. Legacy `NONE` credentials are normalized to empty.
- With credentials `microsocks` runs with `-0`, scrubbing command-line credentials. Credentials are not written to logs, metrics or state files.
- The listener is TCP-probed every `SOCKS_HEALTH_CHECK_INTERVAL` seconds and restarted with backoff if it stops responding; startup waits up to `SOCKS_START_TIMEOUT`.
- SOCKS5 is unencrypted. Restrict `SOCKS_IP` and port publishing; do not expose it directly on untrusted networks.

For an authenticated HTTP proxy forwarding through a loopback-only SOCKS5 listener in the shared network namespace, see [`example/http-proxy/`](example/http-proxy/).

## Control server API

Enable with `CONTROL_SERVER=on`, `CONTROL_IP=0.0.0.0` and `CONTROL_PORT=8000`. Authentication is fail-closed by default. The API serves plain HTTP without TLS; restrict `CONTROL_IP` and port publishing and place an external TLS-terminating reverse proxy in front on untrusted networks.

### Endpoints

| Method | Path | Description |
| :--- | :--- | :--- |
| GET | /v1/status | Connection status, server, reported VPN IP, raw status and `paused` |
| GET | /v1/vpn/status | VPN status (`running` or `stopped`) and `paused` |
| PUT | /v1/vpn/status | Gluetun-compatible start/stop with `{"status":"running"}` or `{"status":"stopped"}` |
| GET | /v1/vpn/settings | Current protocol, region and `allow_lan` setting |
| POST | /v1/vpn/settings | Update `protocol`, `region` and/or `allow_lan` |
| GET | /v1/servers | Available regions from `expressvpnctl get regions` |
| GET | /v1/ip | Public IP info from ipinfo.io (`ip`, `country`, `city`, `organization`, `timestamp`) |
| GET | /v1/publicip/ip | Public IP as `{"public_ip":"x.x.x.x"}` |
| GET | /v1/dns | Nameservers and raw content of `/etc/resolv.conf` |
| GET | /v1/dns/status | DNS status (`running` when nameservers exist, otherwise `stopped`) |
| GET | /v1/dnsleak | DNS leak test result |
| GET | /v1/speedtest | Cloudflare speed test result |
| GET | /v1/health | API health response (`status`, `timestamp`) |
| POST | /v1/connect | Connect to a server (JSON body `{"server":"smart"}` optional) |
| POST | /v1/disconnect | Disconnect the VPN |

- `paused` is `true` after a deliberate disconnect (`POST /v1/disconnect` or `"status":"stopped"`), which also stops automatic reconnection until the next connect; otherwise it is `false`, including while the VPN is down unexpectedly.
- `PUT /v1/vpn/status` with `running` connects to the last requested region (falling back to `SERVER`, then `smart`); `stopped` behaves like `POST /v1/disconnect`. Success returns `{"outcome":"running"}` or `{"outcome":"stopped"}`; any other body returns `400`, a failed operation `502`.
- `/v1/dnsleak` and `/v1/speedtest` run the bundled scripts with `DNS_LEAK_TIMEOUT` and `CLOUDFLARE_SPEED_TIMEOUT`; failures return `500`/`502` JSON.
- `/v1/ip` uses `BEARER` when set, otherwise falls back to `https://ipinfo.io/ip`.
- `/v1/status` `ip` may be `"Unknown"` while connected; use `/v1/ip` or `/v1/publicip/ip` for the egress address.
- `POST /v1/connect` defaults to `smart`; `POST /v1/vpn/settings` accepts partial updates, validates before applying, and returns `400` on invalid input. Connect, disconnect and settings changes persist in `/tmp/expressvpn/desired-state.json`.

### Authentication

Mount a TOML config at `/expressvpn/config.toml` (or set `AUTH_CONFIG`). See [`example/config.toml.example`](example/config.toml.example):

```toml
[[roles]]
name = "admin"
routes = ["GET /v1/status", "GET /v1/vpn/status", "PUT /v1/vpn/status", "GET /v1/vpn/settings", "POST /v1/vpn/settings", "GET /v1/servers", "GET /v1/ip", "GET /v1/publicip/ip", "GET /v1/dns", "GET /v1/dns/status", "GET /v1/dnsleak", "GET /v1/speedtest", "GET /v1/health", "POST /v1/connect", "POST /v1/disconnect"]
auth = "basic"
username = "admin"
password = "changeme"

[[roles]]
name = "api_user"
routes = ["GET /v1/status", "GET /v1/vpn/status", "PUT /v1/vpn/status", "POST /v1/connect", "POST /v1/disconnect"]
auth = "apikey"
apikey = "your-secret-api-key"

# Explicit anonymous access (opt-in; only use on trusted networks):
# [[roles]]
# name = "anonymous"
# routes = ["GET /v1/health"]
# auth = "none"
```

- `auth = "basic"` requires `username` and `password`; `auth = "api_key"`/`"apikey"` requires `api_key`/`apikey`; `auth = "none"` allows anonymous access for that role's routes.
- `routes` lists exact `"METHOD /path"` entries or `"*"`. Omitted, empty or whitespace-only `routes` denies all routes (`403`); set `routes = ["*"]` explicitly for unrestricted access.
- If `AUTH_CONFIG` is missing, configure one env role with `CONTROL_AUTH_TYPE` (`basic`, `api_key`, `apikey` or `none`; unset fails closed), `CONTROL_AUTH_NAME`, `CONTROL_AUTH_USER`, `CONTROL_AUTH_PASSWORD`, `CONTROL_API_KEY` and `CONTROL_AUTH_ROUTES` (comma-separated `METHOD /path` entries or `*`; unset/empty denies all routes).
- Missing `AUTH_CONFIG` and unset `CONTROL_AUTH_TYPE` returns `500` JSON `Authentication configuration missing`. Invalid TOML, empty `roles`, missing credentials or unknown auth types return `500` `Authentication configuration invalid` and log an error. The config is re-read on each request, so replacing it with an invalid file never opens access.
- Failures return `401` JSON with `WWW-Authenticate: Basic realm="ExpressVPN"` when a basic role matches the route, `403` JSON when no role permits the route, and `500` for missing/invalid auth config. API keys work via `X-API-Key` or `Authorization: Bearer <key>`.

```bash
curl -u admin:changeme http://localhost:8000/v1/status
curl -H "X-API-Key: your-secret-api-key" http://localhost:8000/v1/status
curl -X POST -u admin:changeme http://localhost:8000/v1/connect \
  -H "Content-Type: application/json" -d '{"server":"germany-frankfurt-1"}'
```

### Home Assistant

[`example/homeassistant`](example/homeassistant) provides a package (connection, paused, region and public IP entities; protocol/LAN controls; connect, disconnect, speed test and DNS leak actions) and a blueprint that reacts to unexpected disconnects and does nothing while paused.

1. Enable the control API with an API key role permitting the called routes, or set `CONTROL_SERVER=on`, `CONTROL_AUTH_TYPE=api_key`, `CONTROL_API_KEY=<key>` and `CONTROL_AUTH_ROUTES=GET /v1/status,GET /v1/vpn/settings,POST /v1/vpn/settings,GET /v1/ip,GET /v1/speedtest,GET /v1/dnsleak,POST /v1/connect,POST /v1/disconnect`.
2. Copy the package to `<config>/packages/`, enable packages, and replace `http://expressvpn:8000` with a reachable address.
3. Add `expressvpn_api_key: <key>` to `secrets.yaml`.
4. Copy the blueprint to `<config>/blueprints/automation/expressvpn/`, restart Home Assistant and create an automation from it.

## Prometheus metrics

Enable with `METRICS_PROMETHEUS=on`. Metrics are served on `METRICS_IP:METRICS_PORT` at the configured path (the fallback server also accepts `/metrics` as an alias). The endpoint is plain HTTP without authentication; use an external TLS-terminating reverse proxy on untrusted networks.

`METRICS_IP` must be a valid IPv4 or IPv6 literal without a zone identifier. `METRICS_PATH` must be an absolute path ending in `.cgi` (no `..`, `.`, empty segments, `?`, `#`, `\` or control characters; symlinks/hardlinks cannot escape `/expressvpn/www` or collide with `/expressvpn/metrics.cgi`). Invalid values stop startup. `METRICS_VPN_IF` overrides automatic VPN interface detection (`tun0`, otherwise the first `tun*`/`wg*` interface).

### Exported metrics

- `expressvpn_connection_status` (`0`/`1`)
- `expressvpn_connection_state{state}`
- `expressvpn_connection_uptime_seconds`
- `expressvpn_last_state_change_timestamp_seconds`
- `expressvpn_state_changes_total`
- `expressvpn_connect_attempts_total`
- `expressvpn_connect_failures_total`
- `expressvpn_connection_info{server,connected_server,protocol,network_lock}`
- `expressvpn_vpn_ip_info{ip}`
- `expressvpn_public_ip_info{ip}`
- `expressvpn_service_healthy` (`0`/`1`)
- `expressvpn_vpn_desired_connected` (`0`/`1`)
- `expressvpn_vpn_connected` (`0`/`1`)
- `expressvpn_vpn_consecutive_failures`
- `expressvpn_service_health{service}` (`0`/`1`)
- `expressvpn_service_running{service}` (`0`/`1`)
- `expressvpn_service_consecutive_failures{service}`
- `expressvpn_service_health_updated_timestamp_seconds`
- `expressvpn_reconnect_failure_flag` (`0`/`1`)
- `expressvpn_vpn_interface_info{interface}`
- `expressvpn_vpn_interface_up{interface}`
- `expressvpn_vpn_interface_mtu_bytes{interface}`
- `expressvpn_network_rx_bytes_total{interface}`
- `expressvpn_network_tx_bytes_total{interface}`
- `expressvpn_network_rx_packets_total{interface}`
- `expressvpn_network_tx_packets_total{interface}`
- `expressvpn_network_rx_errors_total{interface}`
- `expressvpn_network_tx_errors_total{interface}`
- `expressvpn_network_rx_dropped_total{interface}`
- `expressvpn_network_tx_dropped_total{interface}`
- `expressvpn_metrics_ctl_errors_total`
- `expressvpn_metrics_scrape_duration_seconds`
- `expressvpn_metrics_state_lock_acquired` (`0`/`1`)
- `expressvpn_metrics_last_scrape_timestamp_seconds`

IP labels come from `expressvpnctl get vpnip` and `expressvpnctl get pubip`; `Unknown` is kept as the label value. Use `rate(expressvpn_network_rx_bytes_total[$__rate_interval])` and `rate(expressvpn_network_tx_bytes_total[$__rate_interval])` instead of exporter-side per-second metrics.

```yaml
scrape_configs:
  - job_name: expressvpn
    metrics_path: /metrics.cgi
    static_configs:
      - targets: ["expressvpn:9797"]
```

An example Grafana dashboard is at [`example/expressvpn-grafana-dashboard.json`](example/expressvpn-grafana-dashboard.json) (Grafana 12.2, schemaVersion 42). Import it and choose the Prometheus datasource; configure a sensible `scrape_interval` (for example 15s–30s) so `$__rate_interval` works well.

## Healthcheck

The Docker `HEALTHCHECK` runs every 30 seconds with a 300-second start period, 30-second timeout and 5 retries via `files/healthcheck.sh`.

- External calls are wrapped with `timeout` and capped against an overall 25-second budget (reserving time for `hc-ping.com` when `HEALTHCHECK` is set).
- If `/tmp/expressvpn/reconnect-failure.flag` exists (written after `RECONNECT_FAILURE_THRESHOLD` consecutive reconnect failures), or a fresh, valid, non-symlink `/tmp/expressvpn/service-health.json` reports `"healthy": false`, the healthcheck notifies `/fail` when `HEALTHCHECK` is set and exits `1`. Missing, invalid, oversized, symlinked, future-dated or stale snapshots are ignored safely.
- Set `DDNS` or `IP` to compare your public address with the ExpressVPN public IP from `https://ipinfo.io`. `DDNS` takes precedence over `IP`. `DDNS` resolves IPv4 first (`getent ahostsv4`), falling back to IPv6 only when needed; static `IP` values are validated and classified by family. Invalid or unresolvable values fail the check.
- Comparisons are strictly same-family (`curl -4` for IPv4, `curl -6` for IPv6), normalized (expanded/uppercase IPv6 matches), and cross-family responses fail.
- Optional `BEARER` is sent as `Authorization: Bearer` to `ipinfo.io` only. An unset or empty `BEARER` omits the Authorization header entirely, and healthchecks.io notifications never include it.
- The healthcheck is report-only and never calls `expressvpnctl` or writes flags or `/tmp/expressvpn/desired-state.json`. If the resolved `DDNS`/`IP` equals the ExpressVPN public IP, it notifies `/fail` when `HEALTHCHECK` is set and exits `1`.
- Optional `HEALTHCHECK` pings `https://hc-ping.com/<uuid>` on success and `/fail` on failure; when unset, no healthchecks.io requests are made.
- If neither `DDNS` nor `IP` produces an address and no failure flag/unhealthy snapshot is present, it exits `0` without external network or `expressvpnctl` calls.

## Session persistence and server selection

The activation code is only needed for the first login, but startup still accepts it from `CODE_FILE`, `/run/secrets/expressvpn_code` or `CODE` (in that order; unreadable, empty or oversized files are logged and skipped, and the code is never logged). Both variables are removed from the environment of processes the supervisor starts, but `docker inspect` and `docker exec` still see container variables, so prefer a secret file:

```yaml
services:
  expressvpn:
    secrets:
      - expressvpn_code
secrets:
  expressvpn_code:
    file: ./expressvpn_code.txt
```

The account session is stored under `/opt/expressvpn/etc`; mount a named volume there to preserve it across recreation. Subsequent starts log `Already logged in; skipping activation.` and background mode is re-enabled (up to three attempts; startup continues if all fail).

- `SERVER=smart` lets ExpressVPN choose the location; startup waits briefly for the smart location to refresh.
- Region IDs without a numeric suffix are retried with `-1` (`usa-new-york` → `usa-new-york-1`).
- List regions: `docker exec expressvpn expressvpnctl get regions`.

## DNS leak check

Ensure dependent containers sharing the network namespace use the resolver from this container's `/etc/resolv.conf`. `WHITELIST_DNS` is IPv4-only and no IPv6 leak-protection guarantee is made beyond the scope above. Run the bundled script:

```bash
docker exec expressvpn bash /expressvpn/dnsleaktest.sh
```

Pass `-i <interface|ip>` to bind to a specific interface/source IP. `GET /v1/dnsleak` exposes the same check as JSON.

## Troubleshooting

- **VPN stuck reconnecting on Fedora (missing `tun0`):** the kernel may not create `tun0` automatically. Create one on the host with `sudo tunctl -t tun0` (`tunctl` is in `tunctl` or the `tun`/`usermode-tools` package). See [issue #59](https://github.com/Misioslav/expressvpn/issues/59).
- **Control API `500 Authentication configuration missing`:** mount a valid TOML file at `AUTH_CONFIG`, configure a `CONTROL_AUTH_TYPE` env role, or opt into anonymous mode with `CONTROL_AUTH_TYPE=none` on a trusted network.
- **Control API `403` for an unknown path or wrong method:** authorization runs before dispatch. Add the `METHOD /path` to the role's `routes`, use `"*"` explicitly, or test with a permitted role.
- **`/v1/status` shows `ip: "Unknown"` while connected:** check `/v1/ip`, `/v1/publicip/ip` or `curl https://ipinfo.io/ip` inside the container.
- **Metrics port fails to bind:** the supervisor logs a hint and falls back to the `socat` metrics server. Use an unprivileged port, add `CAP_NET_BIND_SERVICE`, or use `--security-opt seccomp=unconfined`.

## Building

Pinned upstream versions, commit SHAs and checksums are in `Dockerfile` and verified with `sha256sum -c -`; the build also verifies the ExpressVPN installer PGP signature, strips unused GUI/Qt/X11/browser components and sets OCI labels. `expressbuild.sh` loads one host-architecture image by default:

```bash
./expressbuild.sh 14.4.2.17606 test-repo
```

Choose a platform with `PLATFORMS` or the fifth argument (`load` accepts one platform), and push to `misioslav/expressvpn`:

```bash
PLATFORMS=linux/amd64 ./expressbuild.sh 14.4.2.17606 test-repo latest push
PLATFORMS=linux/arm64 ./expressbuild.sh 14.4.2.17606 test-repo latest-arm64 push
PLATFORMS=linux/arm64 ./expressbuild.sh 14.4.2.17606 test-repo 14.4.2.17606-arm64 push
PLATFORMS=linux/amd64,linux/arm64 ./expressbuild.sh 14.4.2.17606 test-repo latest push
```

`CLEANUP` controls optional post-build cleanup: `none` (default), `image` (remove the just-loaded image), `cache` (prune buildx cache only), `all` (both). It never runs a system-wide prune or removes volumes.

For cross-architecture local testing, install QEMU/binfmt and use a `docker-container` builder:

```bash
docker run --privileged --rm tonistiigi/binfmt --install arm64
docker buildx create --name multiarch --driver docker-container --use --bootstrap
docker buildx build --platform linux/arm64 -t local/expressvpn:arm64 --load .
bash scripts/smoke-test.sh local/expressvpn:arm64 linux/arm64
```

`scripts/smoke-test.sh <image> <platform> [expressvpn-version]` verifies architecture, ELF machine types, pinned binaries, shared libraries, shell syntax, service startup and version without an ExpressVPN account or `/dev/net/tun`. Manual end-to-end verification requires a real host with an account, `/dev/net/tun` and `NET_ADMIN`.

## Download

```bash
docker pull misioslav/expressvpn
docker pull misioslav/expressvpn:latest-arm64
docker pull misioslav/expressvpn:14.4.2.17606-arm64
```
