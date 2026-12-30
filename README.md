# ExpressVPN

A containerized ExpressVPN client with a supervised runtime, optional SOCKS5 proxy, Prometheus metrics, a hardened control API and healthcheck integration. It is based on [polkaned/expressvpn](https://github.com/polkaned/dockerfiles/tree/master/expressvpn) with updated automation and safety fixes.

> **Upgrading?** Review [Security fixes and migration notes](#security-fixes-and-migration-notes) before replacing an existing container, especially if you rely on the control API or pass a custom command.

## Contents

- [Features](#features)
- [Security fixes and migration notes](#security-fixes-and-migration-notes)
- [Images and architectures](#images-and-architectures)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Protocols](#protocols)
- [Network Lock, LAN access and DNS whitelist](#network-lock-lan-access-and-dns-whitelist)
- [SOCKS5 proxy](#socks5-proxy)
- [Control server API](#control-server-api)
- [Prometheus metrics](#prometheus-metrics)
- [Healthcheck](#healthcheck)
- [Session persistence and server selection](#session-persistence-and-server-selection)
- [DNS leak check](#dns-leak-check)
- [Troubleshooting](#troubleshooting)
- [Building](#building)
- [Download](#download)

## Features

- ExpressVPN `14.4.0.16799` Linux client (`expressvpnctl`) with headless activation.
- Python 3 standard-library supervisor for startup, VPN reconnection, child-service health and graceful shutdown.
- Protocol selection with validation and unnumbered-region fallback (`usa-new-york` → `usa-new-york-1`).
- Network Lock with optional LAN access, routed LAN CIDRs and DNS resolver whitelisting.
- Optional SOCKS5 proxy (pinned `microsocks`) with authentication, whitelist, argv scrubbing and listener health checks.
- Optional control API with fail-closed authentication, bounded HTTP request parsing and a shared desired-state file.
- Optional Prometheus metrics endpoint with atomic scrape state and rate calculation.
- Healthcheck with optional DDNS/static-IP comparison and healthchecks.io notifications.
- Built on `debian:trixie-slim` for `linux/amd64` and experimental `linux/arm64`.

## Security fixes and migration notes

This runtime hardens behavior that previously failed open or degraded silently:

- **Control API fails closed.** Enabling `CONTROL_SERVER=on` without a valid `AUTH_CONFIG` or `CONTROL_AUTH_TYPE` returns `500` JSON configuration errors instead of allowing anonymous access. Missing files, malformed TOML, empty roles, unknown auth types and missing credentials all fail closed. Anonymous access requires the explicit `CONTROL_AUTH_TYPE=none` opt-in or an `auth = "none"` TOML role, scoped with `routes` (or explicit `routes = ["*"]` / `CONTROL_AUTH_ROUTES="*"`).
- **Role routes fail closed.** Omitting `routes` or setting `routes = []` in a TOML role—or leaving `CONTROL_AUTH_ROUTES` unset or empty for environment-backed auth—no longer grants unrestricted access; it denies all routes with `403` JSON. Existing configs that relied on implicit wildcard access must explicitly set `routes = ["*"]` (or `CONTROL_AUTH_ROUTES="*"`) or list the exact `"METHOD /path"` entries they need.
- **Request validation.** Malformed or invalid JSON returns `400` JSON; oversized bodies return `413`; forbidden routes return `403`; unknown paths return `404` and unsupported methods return `405` once the request is permitted by the matched role; helper failures return `500`/`502` JSON instead of an empty `200 OK`.
- **SOCKS5 validation and secrecy.** Half-configured credentials, `SOCKS_AUTH_ONCE=true` or `SOCKS_WHITELIST` without credentials, and invalid `SOCKS_PORT` values stop startup. With credentials, `microsocks` runs with `-0` argv scrubbing; credentials are not written to logs, metrics or state.
- **Healthcheck auth header.** An empty or unset `BEARER` omits the Authorization header entirely when calling `ipinfo.io`; healthchecks.io notifications never include it.
- **Report-only healthcheck.** On a public IP match, the healthcheck notifies `/fail` when `HEALTHCHECK` is set and exits `1` without calling `expressvpnctl` or writing desired state; the supervisor and control API remain the sole owner of VPN connection state.
- **Metrics lock recovery.** Stale locks are recovered, state is replaced atomically, concurrent scrapes are serialized, and a missing or corrupt state file resets counters and rates to `0`.
- **Configurable metrics bind and plain-text transport.** The built-in control API (`CONTROL_IP=0.0.0.0`), SOCKS5 proxy (`SOCKS_IP=0.0.0.0`) and Prometheus metrics endpoint (`METRICS_IP=0.0.0.0`) keep their existing all-interface defaults for compatibility and serve plain HTTP/SOCKS without TLS. Expose only the ports you need, restrict bind addresses when sharing a host or network namespace, and place an external TLS-terminating reverse proxy in front of HTTP endpoints on untrusted networks.
- **Safe build cleanup.** `CLEANUP` only removes the just-loaded image and/or prunes buildx cache when selected; it never performs a system-wide prune or removes volumes.

See [Building](#building) for the `CLEANUP` options.

## Images and architectures

| Platform | Tags |
| :--- | :--- |
| `linux/amd64` | `misioslav/expressvpn:latest`, `misioslav/expressvpn:14.4.0.16799` |
| `linux/arm64` (experimental) | `misioslav/expressvpn:latest-arm64`, `misioslav/expressvpn:14.4.0.16799-arm64` |

Both architectures use the same `Dockerfile` and official upstream ExpressVPN and `cloudflare-speed-cli` payloads. The two tag sets are independent: publishing an ARM64 image does not replace or overwrite the amd64 tags. Only 64-bit ARM is supported; 32-bit ARM (`armhf` / `linux/arm/v7`) is not supported because upstream does not provide those binaries.

- Docker Hub tags: <https://hub.docker.com/r/misioslav/expressvpn/tags>
- Pull ARM64: `docker pull misioslav/expressvpn:latest-arm64`
- ARM64 feedback: [GitHub issue #60](https://github.com/Misioslav/expressvpn/issues/60)

## Quick start

The container needs `NET_ADMIN`, `SYS_PTRACE` and the `/dev/net/tun` device. It does not require `--privileged`.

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
  --env=LAN_CIDR=192.168.55.0/24 \
  --env=METRICS_PROMETHEUS=on \
  --env=CONTROL_SERVER=on \
  -v expressvpn-state:/opt/expressvpn/etc \
  -v /path/to/config.toml:/expressvpn/config.toml:ro \
  -p 1080:1080 \
  -p 8000:8000 \
  -p 9797:9797 \
  misioslav/expressvpn:latest
```

- Mount `/opt/expressvpn/etc` as a named volume to keep the ExpressVPN account session across container recreation.
- Mount the control API auth config at `/expressvpn/config.toml` (or change `AUTH_CONFIG`) when `CONTROL_SERVER=on`. Without it, the control API returns `500` unless you explicitly set `CONTROL_AUTH_TYPE=none`.
- Ports are optional: remove any publish you do not need. Inbound TCP rules for enabled metrics and control ports are added automatically inside the container.
- All built-in auxiliary services speak plain HTTP or SOCKS5 without built-in TLS and default to binding on `0.0.0.0`. Restrict bind addresses (`CONTROL_IP`, `SOCKS_IP`, `METRICS_IP`) and published host addresses (for example `-p 127.0.0.1:8000:8000`), and use an external TLS-terminating reverse proxy for untrusted networks.

### Docker Compose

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
      - 1080:1080 # SOCKS5 (optional)
      - 8000:8000 # control API (optional)
      - 9797:9797 # metrics (optional)
    environment:
      - CODE=replace-with-activation-code
      - SERVER=smart
      - PROTOCOL=lightwayudp
      - ALLOW_LAN=true
      - LAN_CIDR=192.168.55.0/24
      - METRICS_PROMETHEUS=on
      - CONTROL_SERVER=on
      # - WHITELIST_DNS=192.168.1.1,1.1.1.1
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

### Use the VPN network from another container

```bash
docker run \
  --name=example \
  --net=container:expressvpn \
  maintainer/example:version
```

Dependent containers share the VPN network namespace. This image does not modify or inject resolver settings into dependent containers; point them at the resolver in `/etc/resolv.conf` from the ExpressVPN container after it connects. See [Network Lock, LAN access and DNS whitelist](#network-lock-lan-access-and-dns-whitelist) for the IPv4-only DNS whitelist and IPv6 scope boundary.

## Configuration

### Environment variables

Defaults below match the `Dockerfile` defaults or the runtime fallback when a variable is not set.

| ENV | Description | Default |
| :--- | :--- | :---: |
| `CODE` | ExpressVPN activation code; only needed for the first login | `code` |
| `SERVER` | ExpressVPN region ID or `smart` | `smart` |
| `PROTOCOL` | VPN protocol (`auto`, `lightwayudp`, `lightwaytcp`, `openvpnudp`, `openvpntcp`, `wireguard`) | `lightwayudp` |
| `NETWORK` | Network Lock mode (`on`/`off`; other values are passed to `expressvpnctl set networklock`) | `on` |
| `ALLOW_LAN` | Allow LAN traffic while Network Lock is active | `true` |
| `LAN_CIDR` | Comma-separated LAN CIDRs for return routes through the default gateway | (empty) |
| `WHITELIST_DNS` | Comma-separated IPv4 DNS servers allowed through `iptables` on UDP/TCP port 53 (IPv6 not managed) | (empty) |
| `CONNECTION_CHECK_INTERVAL` | Seconds between supervision loop connection checks | `30` |
| `RECONNECT_FAILURE_THRESHOLD` | Consecutive reconnect failures before writing the failure flag | `3` |
| `DDNS` | Domain to resolve and compare with the ExpressVPN public IP | (unset) |
| `IP` | Static IP to compare with the ExpressVPN public IP | (unset) |
| `BEARER` | ipinfo.io token used by the healthcheck and `/v1/ip` | (empty) |
| `HEALTHCHECK` | healthchecks.io ping UUID | (empty) |
| `METRICS_PROMETHEUS` | Enable the metrics server (`on`/`off`) | `off` |
| `METRICS_IP` | Metrics bind address (IPv4 or IPv6 literal, plain HTTP) | `0.0.0.0` |
| `METRICS_PORT` | Metrics listen port | `9797` |
| `METRICS_PATH` | Metrics path; must be an absolute path ending in `.cgi` (no `..`, `.`, or empty segments, `?`, `#`, `\`, or control characters) | `/metrics.cgi` |
| `METRICS_VPN_IF` | Override automatic `tun0` / first `tun*` interface detection | (auto) |
| `CONTROL_SERVER` | Enable the control API (`on`/`off`) | `off` |
| `CONTROL_IP` | Control API bind address (plain HTTP) | `0.0.0.0` |
| `CONTROL_PORT` | Control API port | `8000` |
| `CONTROL_HEALTH_CHECK_INTERVAL` | Seconds between control API listener health probes | `5` |
| `AUTH_CONFIG` | TOML auth config path | `/expressvpn/config.toml` |
| `CONTROL_AUTH_TYPE` | Fallback env auth type when `AUTH_CONFIG` is missing: `basic`, `api_key` or `none`; unset fails closed | (unset) |
| `CONTROL_AUTH_NAME` | Fallback env role name | `env-role` |
| `CONTROL_AUTH_USER` | Fallback basic auth username | (empty) |
| `CONTROL_AUTH_PASSWORD` | Fallback basic auth password | (empty) |
| `CONTROL_API_KEY` | Fallback API key | (empty) |
| `CONTROL_AUTH_ROUTES` | Fallback env role route allowlist: comma-separated `METHOD /path` entries or `*`; unset/empty denies all routes | (empty) |
| `CONTROL_MAX_REQUEST_LINE_BYTES` | Maximum HTTP request-line size | `8192` |
| `CONTROL_MAX_HEADER_BYTES` | Maximum total HTTP header size | `32768` |
| `CONTROL_MAX_HEADER_COUNT` | Maximum HTTP header count | `100` |
| `CONTROL_MAX_BODY_BYTES` | Maximum HTTP request body size | `65536` |
| `DNS_LEAK_TIMEOUT` | DNS leak test timeout in seconds | `30` |
| `CLOUDFLARE_SPEED_TIMEOUT` | Speed test timeout in seconds | `120` |
| `SOCKS` | Enable the SOCKS5 proxy (`on`/`off`) | `off` |
| `SOCKS_IP` | SOCKS bind address (plain SOCKS5) | `0.0.0.0` |
| `SOCKS_PORT` | SOCKS port (`1`-`65535`) | `1080` |
| `SOCKS_USER` | SOCKS username; legacy `NONE` is treated as empty | (empty) |
| `SOCKS_PASS` | SOCKS password; legacy `NONE` is treated as empty | (empty) |
| `SOCKS_WHITELIST` | Source IPs that bypass SOCKS auth (requires credentials) | (empty) |
| `SOCKS_AUTH_ONCE` | Cache successful SOCKS auth per source IP (`true`/`false`; requires credentials) | `false` |
| `SOCKS_LOGS` | Enable microsocks logs (`false` adds `-q`) | `true` |
| `SOCKS_HEALTH_CHECK_INTERVAL` | Seconds between SOCKS listener health probes | `5` |
| `SOCKS_START_TIMEOUT` | Seconds to wait for the SOCKS listener during startup | `3` |

### Advanced runtime tuning

These optional variables tune supervisor behavior and are normally left at their defaults:

| ENV | Description | Default |
| :--- | :--- | :---: |
| `DESIRED_STATE_FILE` | Desired-state JSON file shared by the supervisor and control API | `/tmp/expressvpn/desired-state.json` |
| `CONNECT_TIMEOUT` | Seconds to wait for a connection confirmation | `30` |
| `CONNECT_POLL_INTERVAL` | Seconds between connection-state polls | `min(2, timeout / 5)` |
| `SERVICE_RESTART_BACKOFF_BASE` | Initial child-service restart backoff in seconds | `0.5` |
| `SERVICE_RESTART_MAX_BACKOFF` | Maximum child-service restart backoff in seconds | `15` |
| `SERVICE_FAILURE_THRESHOLD` | Consecutive child-service failures before marking it unhealthy | `3` |
| `SERVICE_STABLE_UPTIME` | Seconds a child service must remain up to reset its failure count | `30` |
| `SHUTDOWN_TIMEOUT` | Seconds to wait for child services during shutdown | `5` |

### Startup and supervision lifecycle

1. The entrypoint is `/bin/bash /expressvpn/start.sh`, which executes the Python 3 supervisor in `files/supervisor.py`. The supervisor uses only the Python standard library.
2. The supervisor starts the ExpressVPN daemon service, activates `CODE` on first login (using a temporary file removed afterward) and enables `expressvpnctl background enable`. If the session already exists, activation is skipped.
3. It starts the metrics server when enabled, then validates and sets `PROTOCOL`, disables Network Lock for the initial handshake, applies `ALLOW_LAN`, disables autoconnect, waits briefly for a `smart` location refresh and connects to `SERVER`. Region IDs without a numeric suffix are retried with `-1`; missing regions are retried three times with a short delay.
4. The initial connection is strict: on timeout the supervisor writes `/tmp/expressvpn/reconnect-failure.flag` and exits non-zero instead of leaving Network Lock enabled without a tunnel. After a confirmed connection it enables autoconnect, applies Network Lock, LAN routes and DNS whitelist rules.
5. It starts the SOCKS5 proxy and control API when enabled. Each child service (metrics, SOCKS, control API) is monitored; failures are restarted with exponential backoff, and repeated failures mark the service unhealthy. Runtime state is written under `/tmp/expressvpn/` (`supervisor.pid`, `service-health.json`, `desired-state.json`).
6. The supervision loop checks the daemon and connection every `CONNECTION_CHECK_INTERVAL` seconds. When the tunnel is missing or disconnected and the desired state is connected, it reconnects to the current target, reapplies network rules idempotently and clears the failure flag. After `RECONNECT_FAILURE_THRESHOLD` consecutive failures it writes `reconnect-failure.flag` so the healthcheck reports unhealthy.
7. On `SIGTERM`/`SIGINT`, the supervisor stops child services, removes runtime state and exits cleanly.

### Custom command override

If arguments are passed to the container (for example `command: /bin/bash` with `stdin_open: true` and `tty: true`), the supervisor still performs activation, connection setup and starts the supervision loop in a background thread, then runs your command in the foreground. Signals are forwarded and the supervision thread is stopped when your command exits. This keeps interactive shells and custom wrappers usable without losing reconnect supervision.

## Protocols

Supported `PROTOCOL` values:

- `auto`
- `lightwayudp` (default)
- `lightwaytcp`
- `openvpnudp`
- `openvpntcp`
- `wireguard`

An unsupported value stops startup with a clear log message.

## Network Lock, LAN access and DNS whitelist

- Network Lock is kept off during the initial handshake because it can block the connection after a restart. After a confirmed connection (and on reconnect), `files/uname.sh` applies `NETWORK`: `on` maps to `true` (disabled on kernels older than Linux 4.9 with a log message), `off` maps to `false`, and other values are passed through to `expressvpnctl set networklock`.
- `ALLOW_LAN=true` allows LAN traffic while Network Lock is active.
- `LAN_CIDR` adds return routes for each listed CIDR through the container's default gateway and interface. Routes are reapplied after every reconnect.
- `WHITELIST_DNS` adds idempotent IPv4 `iptables` `ACCEPT` rules for UDP and TCP port 53 to `1.1.1.1`-style IPv4 resolvers in chain `xvpn_dns_ip_exceptions`, attached at `OUTPUT` position 1. Existing rules and chains are reused rather than duplicated. IPv6 addresses are skipped with a log message; `ip6tables` is not managed.

All three rule sets are reapplied after reconnects without creating duplicate iptables rules or routes.

### IPv6 and shared network namespace scope

- **IPv4 DNS whitelist only:** `WHITELIST_DNS` manages IPv4 `iptables` rules only (UDP/TCP port 53). IPv6 DNS whitelisting is not managed or guaranteed, and this runtime does not configure `ip6tables`.
- **Shared network namespace resolver requirement:** dependent containers using `--net=container:expressvpn` or `network_mode: service:expressvpn` share this container's network namespace, not its `/etc/resolv.conf` lifecycle. They must be configured to use this container's resolver from `/etc/resolv.conf` after the VPN connects.
- **IPv6 leak-protection boundary:** this image makes no IPv6 leak-protection guarantee beyond the ExpressVPN daemon's own behavior and the host/container network configuration. If IPv6 is enabled on your host or Docker network, verify IPv6 egress and DNS behavior manually or disable IPv6 on the container network.

## SOCKS5 proxy

Enable with `SOCKS=on` and optionally configure:

- `SOCKS_IP` (default `0.0.0.0`) and `SOCKS_PORT` (default `1080`).
- Authentication: set both `SOCKS_USER` and `SOCKS_PASS`.
- `SOCKS_WHITELIST=ip1,ip2`: source IPs that bypass authentication. This is not an allowlist; it does not restrict other clients.
- `SOCKS_AUTH_ONCE=true`: caches successful authentication per source IP. This is risky behind shared/NAT addresses because other clients sharing that IP can be treated as authenticated.
- `SOCKS_LOGS=false`: passes `-q` to `microsocks`.

Security and validation details:

- Half-configured credentials, `SOCKS_AUTH_ONCE=true` without credentials, `SOCKS_WHITELIST` without credentials and `SOCKS_PORT` outside `1-65535` stop startup.
- Legacy `SOCKS_USER=NONE` / `SOCKS_PASS=NONE` values are normalized to empty.
- With credentials, `microsocks` is launched with `-0` so command-line credentials are scrubbed. Credentials are not written to logs, metrics or state files.
- The SOCKS listener is TCP-probed every `SOCKS_HEALTH_CHECK_INTERVAL` seconds and restarted with backoff if it stops responding. Startup waits up to `SOCKS_START_TIMEOUT` seconds for the listener.
- SOCKS5 itself is unencrypted and the default bind address `SOCKS_IP=0.0.0.0` is reachable wherever the port is published or shared. Expose only needed ports, restrict `SOCKS_IP` and port publishing, and avoid exposing SOCKS5 directly on untrusted networks (use an encrypted tunnel or proxy).

## Control server API

Enable the API with `CONTROL_SERVER=on`, `CONTROL_IP=0.0.0.0` and `CONTROL_PORT=8000`. Authentication is fail-closed by default. The built-in API serves plain HTTP without TLS; expose only needed ports, restrict `CONTROL_IP` and port publishing, and place an external TLS-terminating reverse proxy (for example Caddy, nginx or Traefik) in front of it on untrusted networks.

### Endpoints

| Method | Path | Description |
| :--- | :--- | :--- |
| GET | /v1/status | Connection status, server, reported VPN IP and raw status |
| GET | /v1/vpn/status | VPN status (`running` or `stopped`) |
| GET | /v1/vpn/settings | Current protocol, region and `allow_lan` setting |
| POST | /v1/vpn/settings | Update `protocol`, `region` and/or `allow_lan` |
| GET | /v1/servers | List available regions from `expressvpnctl get regions` |
| GET | /v1/ip | Public IP info from ipinfo.io (`ip`, `country`, `city`, `organization`, `timestamp`) |
| GET | /v1/publicip/ip | Public IP as `{"public_ip":"x.x.x.x"}` |
| GET | /v1/dns | Nameservers parsed from `/etc/resolv.conf` and its raw content |
| GET | /v1/dns/status | DNS status (`running` when nameservers exist, otherwise `stopped`) |
| GET | /v1/dnsleak | DNS leak test result |
| GET | /v1/speedtest | Cloudflare speed test result |
| GET | /v1/health | API health response (`status`, `timestamp`) |
| POST | /v1/connect | Connect to a server (JSON body `{"server":"smart"}` optional) |
| POST | /v1/disconnect | Disconnect the VPN |

Notes:

- `/v1/dnsleak` runs the bundled `/expressvpn/dnsleaktest.sh` (from [`macvk/dnsleaktest`](https://github.com/macvk/dnsleaktest)) with `DNS_LEAK_TIMEOUT` and returns parsed DNS servers, IP info and conclusion. Failures or invalid output return `502` JSON with `error`, `raw_output` and `timestamp`.
- `/v1/speedtest` runs [`cloudflare-speed-cli`](https://github.com/kavehtehrani/cloudflare-speed-cli) (`--json`) with `CLOUDFLARE_SPEED_TIMEOUT`. A missing binary returns `500`; failures or invalid JSON return `502` JSON.
- `/v1/ip` uses `BEARER` when set and falls back to unauthenticated `https://ipinfo.io/ip`; fields other than `ip` may be empty when only the fallback is used.
- `/v1/status` reports the `ip` field from `expressvpnctl get vpnip`. Depending on the client/daemon version this can be `"Unknown"` even while the tunnel is connected; use `/v1/ip` or `/v1/publicip/ip` to check the egress address.
- `POST /v1/connect` defaults to `smart` when the body is empty; a supplied `server` must be a string. A successful connect returns `200` and the resolved region name; a failed connect returns `502`. After a successful connect, the control server reasserts the configured IPv4 `WHITELIST_DNS` chain (`xvpn_dns_ip_exceptions`) at `iptables` `OUTPUT` rule 1 while holding the shared control lock so ExpressVPN cannot leave it shadowed behind its own `OUTPUT` chain.
- `POST /v1/vpn/settings` performs partial updates using a JSON object containing any subset of `protocol`, `region` and `allow_lan` (boolean `true`/`false` or case-insensitive string `"true"`/`"false"`). Omitted fields (as well as `null` or empty-string `protocol`/`region`) are left unchanged; unknown fields are ignored, and requests with no supported setting return `400`. All supplied fields are validated before any `expressvpnctl set` call, so any invalid field returns `400` (`{"success":false,"error":"..."}`) with zero `expressvpnctl set` calls and no change to `desired-state.json`. Valid fields are applied in order (`protocol`, `region`, `allow_lan`) without rollback: full success returns `200` with `{"success":true,"applied":[...],"region":"..."}` (`region` is `""` when not updated), while any `expressvpnctl set` failure returns `500` with `{"success":false,"errors":[...],"applied":[...]}` and updates `desired-state.json` only for successfully applied `protocol`/`region` changes (`allow_lan` is not stored there).
- Connect, disconnect and settings updates write `/tmp/expressvpn/desired-state.json` under a file lock using atomic replacement. Control-API connect and disconnect operations also hold a shared control operation lock (`.desired-state.json-control.lock`) so the supervisor defers disconnect enforcement and reconnect ticks until an explicit connect or disconnect completes. The supervisor reads this file so reconnects use the latest requested target, protocol and connected/disconnected state.

### Request and error behavior

All responses use `Content-Type: application/json`. Request parsing is strict and bounded:

- Header names are matched case-insensitively. `Content-Length` must be a single non-negative integer; malformed, negative, duplicate and `Transfer-Encoding` requests are rejected with `400` JSON.
- Request-line, header-byte, header-count and body sizes are bounded by `CONTROL_MAX_*`. Oversized bodies return `413` JSON; malformed requests return `400` JSON without crashing the handler.
- Authentication and route authorization run before method/path dispatch. A request for a route not permitted by any matching role (including an unknown path or unsupported method under a restricted allowlist) returns `403` JSON. Once a request is permitted by a role or explicit anonymous mode, unknown paths return `404` JSON and known paths with an unsupported method return `405` JSON.
- Handler and helper failures return JSON with an appropriate `400`/`500`/`502` status rather than an empty `200 OK`.
- Request logs include only the method, path and HTTP version; passwords, API keys and authorization headers are never logged.

### Authentication

Mount a TOML config at `/expressvpn/config.toml` (or set `AUTH_CONFIG`). See [`example/config.toml.example`](example/config.toml.example):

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

Supported role fields:

- `auth = "basic"` requires `username` and `password`.
- `auth = "api_key"` or `"apikey"` requires `api_key` or `apikey`.
- `auth = "none"` explicitly allows anonymous access for that role's routes.
- `routes` is a list of exact `"METHOD /path"` entries or `"*"`. An omitted, empty or whitespace-only `routes` list denies all routes (`403`); set `routes = ["*"]` explicitly for unrestricted access.

If `AUTH_CONFIG` does not exist, a single role can be configured through environment variables:

- `CONTROL_AUTH_TYPE` (`basic`, `api_key`, `apikey` or `none`; unset fails closed)
- `CONTROL_AUTH_NAME`
- `CONTROL_AUTH_USER`
- `CONTROL_AUTH_PASSWORD`
- `CONTROL_API_KEY`
- `CONTROL_AUTH_ROUTES` (comma-separated `METHOD /path` entries or `*`; unset/empty denies all routes)

Authentication rules:

- If `AUTH_CONFIG` is missing and `CONTROL_AUTH_TYPE` is unset, every request returns `500` JSON `Authentication configuration missing`.
- Invalid TOML, empty `roles`, missing credentials or unknown auth types return `500` JSON `Authentication configuration invalid` and log a clear error.
- The config file is re-read on each request, so replacing it with an invalid file never opens access.
- Failures return `401` JSON with `WWW-Authenticate: Basic realm="ExpressVPN"` when a basic auth role matches the requested route, `403` JSON when no configured role permits the route (including roles with omitted or empty `routes`), and `500` JSON for missing/invalid auth configuration.
- API keys are accepted via `X-API-Key` or `Authorization: Bearer <key>`.

Example requests:

```bash
# Basic auth
curl -u admin:changeme http://localhost:8000/v1/status

# API key auth
curl -H "X-API-Key: your-secret-api-key" http://localhost:8000/v1/status
curl -H "Authorization: Bearer your-secret-api-key" http://localhost:8000/v1/status

# Explicit anonymous health endpoint (when configured)
curl http://localhost:8000/v1/health
```

Update settings, connect and disconnect:

```bash
curl -X POST http://localhost:8000/v1/vpn/settings \
  -H "Content-Type: application/json" \
  -u admin:changeme \
  -d '{"protocol":"lightwayudp","region":"smart","allow_lan":true}'

curl -X POST http://localhost:8000/v1/connect \
  -H "Content-Type: application/json" \
  -u admin:changeme \
  -d '{"server":"germany-frankfurt-1"}'

curl -X POST -u admin:changeme http://localhost:8000/v1/disconnect
```

## Prometheus metrics

Enable with `METRICS_PROMETHEUS=on`.

- `METRICS_IP` defaults to `0.0.0.0` and must be a valid IPv4 or IPv6 address literal without a zone identifier; invalid values stop startup.
- `METRICS_PORT` defaults to `9797`.
- `METRICS_PATH` defaults to `/metrics.cgi` and must be an absolute path ending in `.cgi` (no `..`, `.`, or empty segments, `?`, `#`, `\`, or control characters, and symlinks/hardlinks cannot escape `/expressvpn/www` or collide with `/expressvpn/metrics.cgi`); startup fails with a clear error otherwise.
- `METRICS_VPN_IF` overrides automatic VPN interface detection (`tun0`, then the first `tun*` interface reported by `ip -o link show`).

### Server behavior and state

The primary server is `busybox httpd`, listening on `METRICS_IP:METRICS_PORT` (plain HTTP; IPv6 addresses are formatted as `[METRICS_IP]:METRICS_PORT`) and serving the configured path. If `httpd` cannot start or bind, the supervisor falls back to a `socat`-fronted `metrics-server.sh` on the same bind address and port (`TCP6-LISTEN` with `bind=[addr]` for specific IPv6 addresses) that serves the configured path and also accepts `/metrics` (optionally with a query string) as an alias. Both servers return `405` for non-GET requests and `404` for unknown paths. Because metrics are served over plain HTTP without authentication or TLS, expose only needed ports, restrict `METRICS_IP` and port publishing, and terminate TLS at an external reverse proxy if scraping across untrusted networks.

Scrape state is stored atomically in `/tmp/expressvpn-metrics.state` and serialized with `/tmp/expressvpn-metrics.lock`. Stale locks from dead owners (or older than 30 seconds) are recovered safely, and concurrent scrapes do not corrupt state. The exporter emits Prometheus text format 0.0.4 with `# HELP` and `# TYPE` metadata for every exported metric family (counters for `*_total`, gauges otherwise). Label values escape backslashes, newlines and double quotes. Network byte and packet counters are exported as raw cumulative counters; compute rates in PromQL (for example `rate(expressvpn_network_rx_bytes_total[$__rate_interval])` and `rate(expressvpn_network_tx_bytes_total[$__rate_interval])`) so counter resets and missed scrapes are handled by Prometheus. Legacy state files from older exporters load with safe defaults.

`expressvpn_vpn_interface_up` uses Linux sysfs signals: it is `1` when `operstate` is `up`, or when `operstate` is `unknown`/missing and `carrier` is `1` (or `flags` has `IFF_UP` and carrier is not `0`). Linux TUN devices often report `operstate` as `unknown` while operational. When no VPN interface is detected, the exporter emits `expressvpn_vpn_interface_info{interface=""} 0`, `expressvpn_vpn_interface_up{interface=""} 0` and `expressvpn_vpn_interface_mtu_bytes{interface=""} 0` instead of the full interface metric set.

Supervisor health signals are exported from `/tmp/expressvpn/service-health.json` and `/tmp/expressvpn/reconnect-failure.flag`. Only whitelisted scalar fields are exported (no paths, error strings, targets or arbitrary values): overall health, VPN desired/connected state and consecutive failures, per-service `expressvpn_service_health{service}`, `expressvpn_service_running{service}` and `expressvpn_service_consecutive_failures{service}` for the services `vpn_daemon`, `metrics`, `socks` and `control_server`, the health report timestamp, and `expressvpn_reconnect_failure_flag` (`1` when the failure flag file exists). If the health file is missing, unreadable or malformed, these metrics deterministically report `0` (timestamp `0`) and the scrape still succeeds.

Exporter self-health metrics: `expressvpn_metrics_ctl_errors_total` counts `expressvpnctl` invocation errors and timeouts (persisted in scrape state by the lock-owning scrape), `expressvpn_metrics_scrape_duration_seconds` reports the current scrape render duration, `expressvpn_metrics_state_lock_acquired` is `1` when this scrape acquired the state lock and successfully persisted state or `0` when state persistence was skipped (another live scrape holds the lock) or failed, and `expressvpn_metrics_last_scrape_timestamp_seconds` reports the scrape Unix timestamp. Exported counter values reflect durably persisted increments so concurrent scrapes cannot cause artificial counter resets.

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

IP labels come from `expressvpnctl get vpnip` and `expressvpnctl get pubip`; if the daemon reports `Unknown`, the label contains that value. Use `rate(expressvpn_network_rx_bytes_total[$__rate_interval])` and `rate(expressvpn_network_tx_bytes_total[$__rate_interval])` in dashboards and alerts instead of exporter-side per-second metrics.

### Prometheus scrape config

```yaml
scrape_configs:
  - job_name: expressvpn
    metrics_path: /metrics.cgi
    static_configs:
      - targets: ["expressvpn:9797"]
```

### Grafana dashboard

An example dashboard is provided at [`example/expressvpn-grafana-dashboard.json`](example/expressvpn-grafana-dashboard.json). Import it into Grafana (for example via **Dashboards → Import**) and choose your Prometheus datasource with the `datasource` variable; the `job` and `instance` variables filter the scraped target. Rate and range panels use Prometheus `rate(...[$__rate_interval])` and `increase(...[$__range])` instead of exporter-side `*_bytes_per_second` samples, so configure a sensible Prometheus `scrape_interval` (for example 15s–30s) and let Grafana choose `$__rate_interval`. The dashboard is exported with Grafana 12.2 (schemaVersion 42); older Grafana versions may need minor field adjustments.

## Healthcheck

The Docker `HEALTHCHECK` runs every 2 minutes with a 30-second start period, 10-second timeout and 3 retries by invoking `files/healthcheck.sh`.

- If `/tmp/expressvpn/reconnect-failure.flag` exists (written after `RECONNECT_FAILURE_THRESHOLD` consecutive reconnect failures), the healthcheck notifies `/fail` when `HEALTHCHECK` is set and exits `1`.
- Set `DDNS` or `IP` to compare your public address with the ExpressVPN public IP from `https://ipinfo.io`. `DDNS` takes precedence over `IP`. If `DDNS` is set but empty or cannot be resolved, the healthcheck fails.
- Optional `BEARER` is sent as `Authorization: Bearer` to `ipinfo.io` only. An unset or empty `BEARER` omits the Authorization header entirely, and healthchecks.io notifications never include it.
- The healthcheck is report-only and never calls `expressvpnctl` or writes `/tmp/expressvpn/desired-state.json`. If the resolved `DDNS`/`IP` equals the ExpressVPN public IP, it notifies `/fail` when `HEALTHCHECK` is set and exits `1`; VPN connection lifecycle remains owned solely by the supervisor and control API.
- Optional `HEALTHCHECK` is a healthchecks.io ping UUID. Success pings `https://hc-ping.com/<uuid>`; failures ping `/fail`. When unset, no healthchecks.io requests are made.
- If neither `DDNS` nor `IP` produces an address, the healthcheck exits `0` without external network or `expressvpnctl` calls.

## Session persistence and server selection

`CODE` is only required for the first login. The account session is stored under `/opt/expressvpn/etc`; mount a named volume there so recreating the container preserves it. On subsequent starts the log shows `Already logged in; skipping activation.` and background mode is still enabled.

- Set `SERVER=smart` to let ExpressVPN choose the location. On startup, the supervisor waits briefly for the smart location to refresh before connecting.
- Region IDs without a numeric suffix are retried with `-1` (for example `usa-new-york` resolves to `usa-new-york-1`).
- List available regions inside the container:

```bash
docker exec expressvpn expressvpnctl get regions
```

## DNS leak check

After connecting, ensure dependent containers sharing this network namespace use the resolver from this container's `/etc/resolv.conf` to avoid DNS leaks. Note that `WHITELIST_DNS` is IPv4-only (`iptables`) and this image does not guarantee IPv6 DNS whitelisting or IPv6 leak protection beyond documented assumptions; see [IPv6 and shared network namespace scope](#ipv6-and-shared-network-namespace-scope). Run the bundled DNS leak test script inside the container:

```bash
docker exec expressvpn bash /expressvpn/dnsleaktest.sh
```

Pass `-i <interface|ip>` to bind the check to a specific interface or source IP. The control API endpoint `GET /v1/dnsleak` exposes the same check as JSON when the control server is enabled.

## Troubleshooting

### VPN stuck reconnecting on Fedora (missing `tun0`)

On some Fedora hosts, `/dev/net/tun` is mapped correctly but the host kernel does not automatically create `tun0`, so the container logs `VPN down (missing tun0 or not connected)`.

Create a persistent `tun0` on the host before starting the container:

```bash
sudo tunctl -t tun0
```

Install `tunctl` if needed (`dnf install tunctl` or the relevant `tun`/`usermode-tools` package). See [issue #59](https://github.com/Misioslav/expressvpn/issues/59).

### Control API returns `500 Authentication configuration missing`

The control API fails closed when `CONTROL_SERVER=on` but no auth config exists. Mount a valid TOML file at `AUTH_CONFIG`, configure a `CONTROL_AUTH_TYPE` env role, or explicitly opt into anonymous mode with `CONTROL_AUTH_TYPE=none` on a trusted network.

### Control API returns `403` for an unknown path or wrong method

Authorization runs before dispatch. If your role has omitted/empty `routes` or uses a route allowlist that does not include the requested `METHOD /path`, the server returns `403` without revealing whether the route exists. Add the entry to the role's `routes`, use `"*"` explicitly, or test with a role that permits the route.

### `/v1/status` shows `ip: "Unknown"` while connected

`expressvpnctl get vpnip` can report `Unknown` on some client versions even when the tunnel is up. Check `/v1/ip`, `/v1/publicip/ip`, or run `curl https://ipinfo.io/ip` inside the container to verify the egress address.

### Metrics port fails to bind

The supervisor logs a hint and falls back to the `socat` metrics server. If binding privileged ports fails, use a port at or above the kernel's unprivileged port minimum, add `CAP_NET_BIND_SERVICE`, or start the container with `--security-opt seccomp=unconfined`.

## Building

Supported platforms are `linux/amd64` and `linux/arm64` (64-bit ARM only; 32-bit ARM is not supported because upstream ExpressVPN and `cloudflare-speed-cli` payloads do not provide those builds). Pinned upstream versions, commit SHAs and checksums are defined in `Dockerfile` and verified by `tests/provenance_test.sh`.

`expressbuild.sh` loads one image for the host architecture by default:

```bash
./expressbuild.sh 14.4.0.16799 test-repo
```

Choose a platform explicitly with `PLATFORMS` or the optional fifth argument:

```bash
./expressbuild.sh 14.4.0.16799 test-repo latest load linux/arm64
PLATFORMS=linux/amd64 ./expressbuild.sh 14.4.0.16799 test-repo latest load
```

Push the `linux/amd64` image (default push target; keeps the existing `latest` and version tags):

```bash
./expressbuild.sh 14.4.0.16799 test-repo latest push
./expressbuild.sh 14.4.0.16799 test-repo 14.4.0.16799 push
```

Push the separate `linux/arm64` image under its own `-arm64` tags:

```bash
PLATFORMS=linux/arm64 ./expressbuild.sh 14.4.0.16799 test-repo latest-arm64 push
PLATFORMS=linux/arm64 ./expressbuild.sh 14.4.0.16799 test-repo 14.4.0.16799-arm64 push
```

Both tag sets coexist in the registry. The fifth argument takes precedence over `PLATFORMS`; `load` accepts only one platform. `CLEANUP` controls optional post-build cleanup:

- `none` (default): no cleanup
- `image`: remove the just-loaded local image
- `cache`: prune buildx cache only
- `all`: both

`CLEANUP` never runs a system-wide prune and never removes volumes. Explicitly requesting both platforms builds one multi-architecture manifest under a single tag:

```bash
PLATFORMS=linux/amd64,linux/arm64 ./expressbuild.sh 14.4.0.16799 test-repo latest push
```

The active Docker buildx builder must support every requested platform. On hosts that need to test the other architecture locally, install QEMU/binfmt and use a `docker-container` builder:

```bash
docker run --privileged --rm tonistiigi/binfmt --install arm64
docker buildx create --name multiarch --driver docker-container --use --bootstrap
docker buildx build --platform linux/arm64 -t local/expressvpn:arm64 --load .
bash scripts/smoke-test.sh local/expressvpn:arm64 linux/arm64
```

`scripts/smoke-test.sh <image> <platform> [expressvpn-version]` verifies architecture, ELF machine types, pinned binaries, shared libraries, shell syntax, ExpressVPN service startup and the expected version. It does not need an ExpressVPN account, credentials or `/dev/net/tun`. CI runs it on `linux/amd64` (`ubuntu-latest`) and `linux/arm64` (`ubuntu-24.04-arm`); if the native ARM64 runner is unavailable, enable QEMU (`docker/setup-qemu-action@v3` with `platforms: arm64`) before the same build and smoke-test commands.

Automated CI tests are credential-free. Manual end-to-end verification requires a real host with an ExpressVPN account, `/dev/net/tun`, and `NET_ADMIN`.

Run the local runtime test suites with:

```bash
bash tests/healthcheck_test.sh
bash tests/metrics_test.sh
bash tests/provenance_test.sh
bash tests/runtime_characterization_test.sh
bash tests/expressbuild_test.sh
bash tests/smoke_test_test.sh
python3 tests/network_rules_test.py -v
python3 tests/socks_integration_test.py -v
python3 tests/supervisor_lifecycle_test.py -v
python3 tests/control_api_test.py -v
python3 tests/metrics_test.py -v
python3 tests/docs_alignment_test.py -v
```

## Download

```bash
docker pull misioslav/expressvpn
```

For the experimental ARM64 image:

```bash
docker pull misioslav/expressvpn:latest-arm64
docker pull misioslav/expressvpn:14.4.0.16799-arm64
```
