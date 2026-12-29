# ExpressVPN Container Runtime Behavior Baseline

Captured from commit `580c4f2b4b270e6a8d4a66ed718ce22c7243c4aa` (`Misioslav/expressvpn`, branch base `master`) before any runtime rewrite.
Tracking reference: [Homelab/meta#440](https://gitea.maykel.me/Homelab/meta/issues/440).

This document records the exact current behavior contract of the container runtime, build pipeline, and test harness, plus confirmed defects (`F-01`..`F-13`) so later changes can distinguish intentional fixes from regressions.

---

## 1. Image, Entrypoint, and Command Override

- **Base image (`Dockerfile`):** `debian:${DISTRIBUTION}` (`DISTRIBUTION="trixie-slim"`), two-stage build compiling `microsocks` from source in stage 1 (`microsocks-builder`) and installing ExpressVPN `14.4.0.16799` plus `cloudflare-speed-cli`, `busybox`, `socat`, `jq`, `iptables`, `iproute2`, `curl`, `python3`, `python3-tomli` in stage 2.
- **Entrypoint (`Dockerfile`):** `ENTRYPOINT ["/bin/bash", "/expressvpn/start.sh"]`
- **Healthcheck (`Dockerfile`):** `HEALTHCHECK --start-period=30s --timeout=10s --interval=2m --retries=3 CMD bash /expressvpn/healthcheck.sh`
- **Startup flow (`files/start.sh:main`):**
  1. Verify `expressvpnctl` is on `PATH` (`has_ctl`), else log and exit `1`.
  2. `restore_resolver`: if `/etc/resolv.conf` exists, copy to `.bak`, `umount /etc/resolv.conf` (ignore errors), restore `.bak`, remove `.bak`.
  3. `restart_service`: detect `/etc/init.d/expressvpn-service` or `/etc/init.d/expressvpn`, stop (ignore error), start via `service <name> start` or exit `1`.
  4. `activate_account`: require non-empty `CODE` (exit `1` if empty), poll `timeout 5s expressvpnctl status` up to 60 attempts x 2s, write `CODE` to a temporary file, run `expressvpnctl --timeout 60 login <code_file>`, treat `"Already logged into account"` output as success, remove temp file, and run `expressvpnctl background enable` (best effort).
  5. `start_metrics_exporter`: when `METRICS_PROMETHEUS=on`, validate `METRICS_PATH` and launch `busybox httpd` (with `socat` fallback to `metrics-server.sh` if `httpd` dies within 1s) plus `allow_inbound_port`.
  6. `configure_preferences`:
     - Set protocol (`PROTOCOL`, empty -> `auto`, lowercased, allowed: `auto`, `lightwayudp`, `lightwaytcp`, `openvpnudp`, `openvpntcp`, `wireguard`; invalid or failed `set protocol` exits `1`).
     - Disable Network Lock (`expressvpnctl set networklock false`), set `allowlan` (`ALLOW_LAN`, default `true`), set `autoconnect false`, run `expressvpnctl disconnect`.
     - If `SERVER=smart`, poll `expressvpnctl get smart` up to 15 attempts x 2s for a change (`wait_for_smart_location`).
     - `connect_region_with_retries`: 3 attempts x 2s delay (retries only on exit status `2`, meaning all candidate names failed with `cannot find region`). Candidates for `<region>` are normalized (`trim`, lowercase, space/`_` to `-`, collapse/strip `-`, empty -> `smart`) and `<normalized>-1` when not `smart` and not ending in `-[0-9]+`. Failure exits `1`.
     - `wait_for_connection`: polls `expressvpnctl get connectionstate == Connected` up to 15 attempts x 2s, then calls `ensure_dns_whitelist_position`. **Defect F-10(b):** on timeout it only logs and returns `0`, continuing startup.
     - Run `bash /expressvpn/uname.sh` to apply `NETWORK` (`on` requires kernel >= `4.9`, else disables Network Lock).
     - Set `expressvpnctl set autoconnect true` (best effort).
     - `apply_lan_routes`: if `ALLOW_LAN=true` and `LAN_CIDR` is non-empty, read default route gateway and interface via `ip route show default` and run `ip route replace <cidr> via <gateway> dev <iface>` for each comma/space-separated CIDR.
  7. `apply_dns_whitelist`: when `WHITELIST_DNS` is non-empty and `iptables` exists, wait up to 10x1s for chain `xvpn_dns_ip_exceptions` (creating it if absent), insert `-I OUTPUT 1 -j xvpn_dns_ip_exceptions` if not already attached, and append `-p udp -m udp --dport 53 -j ACCEPT` for each address. **Defect F-10(e):** UDP/53 only; TCP/53 rules are not added.
  8. `start_socks_proxy`: when `SOCKS=on`, launch `microsocks` in the background.
  9. `start_control_server`: when `CONTROL_SERVER=on`, launch `/expressvpn/control-server.sh &` and call `allow_inbound_port`.
  10. `start_supervisor` + `trap 'stop_supervisor' EXIT`: start `supervise_connection_loop` in background.
  11. **Command override:** if arguments (`$# > 0`) were passed to `start.sh`, execute `"$@"`, stop supervisor on completion, and exit with the command's exit code. Otherwise `wait "${supervisor_pid}"` and stop supervisor.
- **Supervision loop (`files/start.sh:supervise_connection_loop`):**
  - Every `CONNECTION_CHECK_INTERVAL` seconds (default `30`), checks `connectionstate == Connected` AND `-d /sys/class/net/tun0`.
  - If down, calls `connect_region "${SERVER:-smart}"`. On success, calls `wait_for_connection`, resets `failure_count=0`, and removes `/tmp/expressvpn/reconnect-failure.flag`. **Defect F-10(c):** does not re-run `apply_lan_routes`. **Defect F-10(d):** target stays fixed at startup `SERVER`, so `/v1/disconnect` is overridden on the next loop tick and `/v1/connect` or `/v1/vpn/settings` region changes do not update the supervisor target.
  - On failure, increments `failure_count`; if `RECONNECT_FAILURE_THRESHOLD > 0` and `failure_count >= RECONNECT_FAILURE_THRESHOLD`, creates `/tmp/expressvpn/reconnect-failure.flag`.

---

## 2. Environment Variables and Defaults

### Container `Dockerfile` ENV defaults and runtime overrides

| Variable | `Dockerfile` `ENV` | Script fallback default | Used in | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `CODE` | `"code"` | `${CODE:-}` (required) | `files/start.sh` | Empty `CODE` exits `1` in `activate_account` |
| `SERVER` | `"smart"` | `smart` | `files/start.sh`, `files/healthcheck.sh` | Region ID or `smart` |
| `PROTOCOL` | `"lightwayudp"` | `lightwayudp` (`set_protocol ""` -> `auto`) | `files/start.sh`, `files/metrics.cgi` | Case-insensitive; validated set |
| `NETWORK` | `"on"` | `on` | `files/uname.sh` | `"on"` checks `uname -r >= 4.9`; any other value calls `set_network_lock "$NETWORK"` (`off` -> `false`) |
| `ALLOW_LAN` | `"true"` | `true` | `files/start.sh` | Controls `expressvpnctl set allowlan` and `apply_lan_routes` |
| `LAN_CIDR` | `""` | `""` | `files/start.sh` | Comma- or space-separated CIDRs |
| `WHITELIST_DNS` | *(unset)* | `""` | `files/start.sh` | Comma- or space-separated DNS IPs |
| `CONNECTION_CHECK_INTERVAL` | *(unset)* | `30` | `files/start.sh` | Seconds between supervisor checks |
| `RECONNECT_FAILURE_THRESHOLD` | *(unset)* | `3` | `files/start.sh` | Consecutive failures before writing `/tmp/expressvpn/reconnect-failure.flag`; `<= 0` disables flagging |
| `DDNS` | *(unset)* | *(unset)* | `files/healthcheck.sh` | Presence (`${DDNS+x}`) triggers DDNS mode; empty or unresolved `DDNS` fails healthcheck |
| `IP` | *(unset)* | `""` | `files/healthcheck.sh` | Static IP checked only when `DDNS` is unset |
| `BEARER` | `""` | `""` | `files/healthcheck.sh`, `files/control-server.sh` | `ipinfo.io` bearer token (`healthcheck.sh` sends header even when empty: **F-08**) |
| `HEALTHCHECK` | `""` | `""` | `files/healthcheck.sh` | `hc-ping.com/<HEALTHCHECK>` UUID |
| `METRICS_PROMETHEUS` | `"off"` | `off` | `files/start.sh` | `on` enables metrics exporter |
| `METRICS_PORT` | `"9797"` | `9797` | `files/start.sh` | Bound on `0.0.0.0` |
| `METRICS_PATH` | `"/metrics.cgi"` | `/metrics.cgi` | `files/start.sh` | Must start with `/` and end with `.cgi` |
| `METRICS_VPN_IF` | *(unset)* | `""` | `files/metrics.cgi` | Overrides `tun0` / `tun*` auto-detection (undocumented in `README.md`) |
| `METRICS_EXPECTED_PATH` | *(unset)* | `/metrics.cgi` | `files/metrics-server.sh` | Set by `start_metrics_fallback` |
| `CONTROL_SERVER` | `"off"` | `off` | `files/start.sh` | `on` starts `control-server.sh` |
| `CONTROL_IP` | `"0.0.0.0"` | `0.0.0.0` | `files/start.sh`, `files/control-server.sh` | Control server bind IP |
| `CONTROL_PORT` | `"8000"` | `8000` | `files/start.sh`, `files/control-server.sh` | Control server TCP port |
| `AUTH_CONFIG` | `"/expressvpn/config.toml"` | `/expressvpn/config.toml` | `files/control-server.sh` | TOML auth config path |
| `CONTROL_AUTH_TYPE` | *(unset)* | `""` | `files/control-server.sh` | Env role fallback when `AUTH_CONFIG` missing (`basic`, `api_key`/`apikey`, `none`) |
| `CONTROL_AUTH_NAME` | *(unset)* | `env-role` | `files/control-server.sh` | Env role name |
| `CONTROL_AUTH_USER` | *(unset)* | `""` | `files/control-server.sh` | Env role Basic username |
| `CONTROL_AUTH_PASSWORD` | *(unset)* | `""` | `files/control-server.sh` | Env role Basic password |
| `CONTROL_API_KEY` | *(unset)* | `""` | `files/control-server.sh` | Env role API key / Bearer token |
| `CONTROL_AUTH_ROUTES` | *(unset)* | `*` | `files/control-server.sh` | Comma-separated `METHOD /path` entries |
| `DNS_LEAK_TIMEOUT` | *(unset)* | `30` | `files/control-server.sh` | Timeout (seconds) for `/v1/dnsleak` (undocumented in `README.md`) |
| `CLOUDFLARE_SPEED_TIMEOUT` | *(unset)* | `120` | `files/control-server.sh` | Timeout (seconds) for `/v1/speedtest` |
| `DNSLEAK_OUTPUT` | *(unset)* | `""` | `files/dnsleaktest.sh` | Set to `json` by `control-server.sh` |
| `SOCKS` | `"off"` | `off` | `files/start.sh` | `on` starts `microsocks` |
| `SOCKS_IP` | `"0.0.0.0"` | `0.0.0.0` | `files/start.sh` | `microsocks -i` bind IP |
| `SOCKS_PORT` | `"1080"` | `1080` | `files/start.sh` | `microsocks -p` port |
| `SOCKS_USER` | `""` | `""` | `files/start.sh` | Case-insensitive `NONE` normalized to empty |
| `SOCKS_PASS` | `""` | `""` | `files/start.sh` | Case-insensitive `NONE` normalized to empty |
| `SOCKS_WHITELIST` | `""` | `""` | `files/start.sh` | Passed as `-w <value>` |
| `SOCKS_AUTH_ONCE` | `"false"` | `false` | `files/start.sh` | `true` passes `-1` |
| `SOCKS_LOGS` | `"true"` | `true` | `files/start.sh` | `false` passes `-q` |

### Build and Test Variables

| Variable / Arg | Default | Used in | Notes |
| :--- | :--- | :--- | :--- |
| `EXPRESSVPN_VERSION` | `14.4.0.16799` | `Dockerfile`, `scripts/smoke-test.sh` | Arg 1 of `expressbuild.sh`; optional arg 3 or env in `smoke-test.sh` |
| `DISTRIBUTION` | `trixie-slim` | `Dockerfile`, `expressbuild.sh` | Passed as `--build-arg DISTRIBUTION=trixie-slim` |
| `PLATFORMS` | host arch (`load`) / `linux/amd64` (`push`) | `expressbuild.sh` | Overridden by arg 5 of `expressbuild.sh` |

---

## 3. Build Commands and Independent Tag Sets

- **Script signature (`expressbuild.sh`):**
  `./expressbuild.sh <version> <repository> [tag] [action] [platforms]`
  - `tag` defaults to `latest`; `action` defaults to `load` (`load` or `push`).
  - `platforms` defaults to `linux/amd64` when `action=push`, or host architecture (`x86_64`/`amd64` -> `linux/amd64`, `aarch64`/`arm64` -> `linux/arm64`) when `action=load`.
  - Only `linux/amd64` and `linux/arm64` are supported (32-bit ARM such as `linux/arm/v7` is rejected).
  - `load` rejects comma-separated multi-platform values before invoking `docker buildx build`.
  - `check_builder_support` parses `docker buildx inspect --bootstrap` `Platforms:` and exits `1` with guidance if any requested platform is absent.
  - **Defect F-09:** after a successful `action=load`, `expressbuild.sh` executes `docker system prune -a -f --volumes`.
  - **Defect F-12:** `Dockerfile` builds `microsocks` via unpinned `git clone --depth 1` (`master`) and installs `cloudflare-speed-cli` via `curl ... | sh` from `main/install.sh` without checksums.
- **Independent tag sets:**
  - `linux/amd64`: `<repository>/expressvpn:latest` and `<repository>/expressvpn:<version>` (e.g. `14.4.0.16799`) via default `push` (`linux/amd64`).
  - `linux/arm64`: `<repository>/expressvpn:latest-arm64` and `<repository>/expressvpn:<version>-arm64` via `PLATFORMS=linux/arm64` (or arg 5 `linux/arm64`).
  - Multi-arch manifest: `PLATFORMS=linux/amd64,linux/arm64 ./expressbuild.sh <version> <repository> <tag> push`.
- **CI (`.github/workflows/build.yml`):**
  - `build-script-tests`: runs `bash -n` on `expressbuild.sh`, `scripts/smoke-test.sh`, `tests/expressbuild_test.sh`, `tests/smoke_test_test.sh` and executes `tests/expressbuild_test.sh` and `tests/smoke_test_test.sh`. (**Defect F-13:** runtime scripts under `files/` are not tested in CI.)
  - `build-and-smoke`: builds and runs `scripts/smoke-test.sh` on `ubuntu-latest` (`linux/amd64`) and `ubuntu-24.04-arm` (`linux/arm64`).

---

## 4. Control Server API (`files/control-server.sh`)

- **Listener:** `socat -T30 TCP-LISTEN:${CONTROL_PORT},reuseaddr,fork[,bind=${CONTROL_IP}]` invoking `control-server.sh --handle` per connection (`CONTROL_IP=0.0.0.0`, `CONTROL_PORT=8000`).
- **Authentication:**
  - If `AUTH_CONFIG` exists, parsed via `python3` (`tomllib`/`tomli`) into `[[roles]]` arrays (`name`, `auth`, `username`, `password`, `api_key`/`apikey`, `routes`). Cached by file `mtime` (`stat -c %Y`) while `ROLE_COUNT > 0`. Invalid TOML sets `AUTH_CONFIG_ERROR="parse"` and returns `500 {"error":"Authentication configuration invalid"}`.
  - If `AUTH_CONFIG` does not exist and `CONTROL_AUTH_TYPE` is non-empty, creates 1 role from `CONTROL_AUTH_*` env vars.
  - **Defect F-01:** if `AUTH_CONFIG` is missing and `CONTROL_AUTH_TYPE` is unset/empty, `ROLE_COUNT=0` and `check_auth` returns `0` (anonymous full access).
  - **Defect F-07:** TOML with `roles = []` produces `parse_output=""`, which `while ... <<< "$parse_output"` reads as one empty role (`auth=""`, empty user/pass, all routes allowed), failing basic auth with `401 Unauthorized` + `WWW-Authenticate: Basic`.
  - `auth = "basic"` (or `""`): requires `Authorization: Basic <base64>` with non-empty `username` and `password` matching the role.
  - `auth = "api_key"` or `"apikey"`: checks `X-API-Key` first, then `Authorization: Bearer <token>`.
  - `auth = "none"`: allows matching route without credentials.
  - Route check: `UPPER_METHOD /path` (query string stripped) must match an entry in `routes` or `*` (empty `routes` allows all). Matching credentials on disallowed route -> `403 {"error":"Route not permitted for configured credentials"}`; unauthenticated -> `401 {"error":"Authentication required"}`.
- **Request parsing (`handle_connection`):**
  - Reads request line (`METHOD /path HTTP/...`) and headers until blank line, extracting `Authorization`, `X-API-Key`, and `Content-Length`.
  - **Defect F-04:** `if (( content_length > 0 ))` treats `Content-Length` as an unvalidated Bash arithmetic expression (non-numeric values like `abc` crash under `set -euo pipefail` with no HTTP response; body/header sizes are unbounded).
  - **Defect F-05:** `http_response` evaluates command substitutions like `"$(run_dns_leak_test)"`; when `run_dns_leak_test` fails in `jq` on invalid JSON from `dnsleaktest.sh`, the subshell aborts and `control-server.sh` either emits an empty `200 OK` (`Content-Length: 0`) or exits without a body.

### Endpoints and Response Shapes

| Method | Path | Success Status | Response JSON Shape | Error / Fallback Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/v1/status` | `200 OK` | `{"connected":bool,"server":"...","ip":"...","status":"..."}` | If `expressvpnctl status` fails: `{"connected":false,"server":"","ip":"","status":"ExpressVPN not running"}` |
| `GET` | `/v1/vpn/status` | `200 OK` | `{"status":"running"\|"stopped"}` | `"running"` only when `get connectionstate` is `"Connected"` |
| `GET` | `/v1/vpn/settings` | `200 OK` | `{"protocol":"...","region":"...","allow_lan":"..."}` | Empty strings when `expressvpnctl get` fails |
| `POST` | `/v1/vpn/settings` | `200 OK` | `{"success":true,"applied":[...],"region":"..."}` | Body accepts `protocol`, `region`, `allow_lan`. Empty body / no supported keys / invalid `protocol` / non-bool `allow_lan` return `{"success":false,"error":"..."}`; `expressvpnctl set` failure returns `{"success":false,"errors":[...],"applied":[...]}`. **Subshell bug (`F-05`):** `update_body=$(update_vpn_settings ...)` discards `UPDATE_STATUS_CODE`, so HTTP status is always `200 OK` instead of `400`/`500`. |
| `GET` | `/v1/servers` | `200 OK` | `["region-1","region-2",...]` | `[]` when `expressvpnctl get regions` fails |
| `GET` | `/v1/ip` | `200 OK` | `{"ip":"...","country":"...","city":"...","organization":"...","timestamp":"YYYY-MM-DDTHH:MM:SSZ"}` | Uses `https://ipinfo.io` with `BEARER` if set, falls back to `https://ipinfo.io/ip` |
| `GET` | `/v1/publicip/ip` | `200 OK` | `{"public_ip":"..."}` | Derived from `get_public_ip`; empty string on failure |
| `GET` | `/v1/dns` | `200 OK` | `{"dns_servers":[...],"resolv_conf":"..."}` | Reads `/etc/resolv.conf` `nameserver` entries |
| `GET` | `/v1/dns/status` | `200 OK` | `{"status":"running"\|"stopped"}` | `"running"` if `dns_servers` length > 0 |
| `GET` | `/v1/dnsleak` | `200 OK` | `{"dns_servers_found":[...],"ip_info":{...},"conclusion":"...","raw_output":"...","timestamp":"..."}` | Non-zero `dnsleaktest.sh` exit -> `200` `{"error":"DNS leak test failed","raw_output":"...","timestamp":"..."}`; invalid JSON triggers **F-05** |
| `GET` | `/v1/speedtest` | `200 OK` | Raw JSON output from `cloudflare-speed-cli --json` (lines before `^Saved:`) | Missing CLI -> `200 {"error":"cloudflare-speed-cli not installed"}`; failure -> `200 {"error":"cloudflare-speed-cli failed",...}` |
| `GET` | `/v1/health` | `200 OK` | `{"status":"ok","timestamp":"YYYY-MM-DDTHH:MM:SSZ"}` | Static API health response |
| `POST` | `/v1/connect` | `200 OK` | `{"success":bool,"message":"...","server":"..."}` | Optional JSON `{"server":"..."}` (default `"smart"`); tries `region_candidates` |
| `POST` | `/v1/disconnect` | `200 OK` | `{"success":bool,"message":"..."}` | Calls `expressvpnctl disconnect` |
| `*` | *(unmatched)* | `404 Not Found` | `{"error":"Endpoint not found"}` | JSON error |

---

## 5. Prometheus Metrics (`files/metrics.cgi`, `files/metrics-server.sh`, `files/start.sh`)

- **Path and server behavior:**
  - `start.sh` requires `METRICS_PATH` to start with `/` and end with `.cgi` (default `/metrics.cgi`).
  - `busybox httpd` serves files under `/expressvpn/www` with `*.cgi:/bin/bash`, so it serves `METRICS_PATH` only (not `/metrics`).
  - If `busybox httpd` fails to bind within 1s, `start_metrics_fallback` starts `socat` -> `files/metrics-server.sh` with `METRICS_EXPECTED_PATH=${METRICS_PATH}`. `metrics-server.sh` accepts `GET` on both `${METRICS_EXPECTED_PATH}` and `/metrics` (`405` on non-`GET`, `404` on other paths, `500` if `metrics.cgi` fails) and strips the first two CGI header lines (`Content-Type:` and blank line). (**Defect F-11:** doc/path mismatch; additionally `files/metrics-server.sh` and `files/metrics.cgi` are committed as `100644` and `start.sh` only `chmod +x` the copy under `/expressvpn/www`, so direct execution in the socat fallback hits `Permission denied`.)
- **State and lock (`/tmp/expressvpn-metrics.state`, `/tmp/expressvpn-metrics.lock`):**
  - Uses `mkdir /tmp/expressvpn-metrics.lock` + `trap 'rmdir ...' EXIT`.
  - **Defect F-06:** if `/tmp/expressvpn-metrics.lock` already exists (e.g., crashed scrape), `state_update` stays `false` forever: counters (`state_changes`, `connect_attempts`, `connect_failures`, `connected_since`, `last_net_ts`) are never persisted and the stale lock is never cleaned up. State writes overwrite `${state_file}` directly rather than atomically.
- **Interface detection:** `METRICS_VPN_IF` if non-empty, else `/sys/class/net/tun0` if present, else first `tun[0-9]+` from `ip -o link show`.
  - **Defect F-11:** `expressvpn_vpn_interface_up` is `1` only when `/sys/class/net/$vpn_if/operstate == "up"`; Linux TUN interfaces frequently report `operstate` as `unknown` while operational (needs live validation).
- **Emitted metrics (Prometheus text `0.0.4`):**
  - Always emitted:
    - `expressvpn_connection_status` (`0` or `1`)
    - `expressvpn_connection_state{state="<state>"} 1`
    - `expressvpn_connection_uptime_seconds`
    - `expressvpn_last_state_change_timestamp_seconds`
    - `expressvpn_state_changes_total`
    - `expressvpn_connect_attempts_total`
    - `expressvpn_connect_failures_total`
    - `expressvpn_connection_info{server="...",connected_server="...",protocol="...",network_lock="..."} 1`
    - `expressvpn_vpn_ip_info{ip="..."} 1`
    - `expressvpn_public_ip_info{ip="..."} 1`
  - When `/sys/class/net/$vpn_if/statistics` exists:
    - `expressvpn_vpn_interface_info{interface="<if>"} 1`
    - `expressvpn_vpn_interface_up{interface="<if>"} 0|1`
    - `expressvpn_vpn_interface_mtu_bytes{interface="<if>"}`
    - `expressvpn_network_rx_bytes_total{interface="<if>"}`
    - `expressvpn_network_tx_bytes_total{interface="<if>"}`
    - `expressvpn_network_rx_bytes_per_second{interface="<if>"}` *(undocumented in `README.md`, **F-11**)*
    - `expressvpn_network_tx_bytes_per_second{interface="<if>"}` *(undocumented in `README.md`, **F-11**)*
    - `expressvpn_network_rx_packets_total{interface="<if>"}`
    - `expressvpn_network_tx_packets_total{interface="<if>"}`
    - `expressvpn_network_rx_errors_total{interface="<if>"}`
    - `expressvpn_network_tx_errors_total{interface="<if>"}`
    - `expressvpn_network_rx_dropped_total{interface="<if>"}`
    - `expressvpn_network_tx_dropped_total{interface="<if>"}`
  - When interface or `statistics` directory is absent:
    - `expressvpn_vpn_interface_info{interface=""} 0`
    - `expressvpn_vpn_interface_up{interface=""} 0`
    - `expressvpn_vpn_interface_mtu_bytes{interface=""} 0`

---

## 6. Healthcheck Behavior (`files/healthcheck.sh`)

1. If `/tmp/expressvpn/reconnect-failure.flag` exists: ping `https://hc-ping.com/${HEALTHCHECK}/fail` (if `HEALTHCHECK` non-empty) and exit `1`.
2. Target resolution (`resolve_check_ip`):
   - If `DDNS` is set (`${DDNS+x}`): if empty, return nothing; else resolve via `getent ahostsv4 "$DDNS"` (fallback `getent hosts "$DDNS"`). If empty, notify `/fail` and exit `1`.
   - Else if `IP` is non-empty: use `IP`.
   - Else (neither `DDNS` nor `IP`): exit `0` immediately without contacting `ipinfo.io` or `hc-ping.com`.
3. Fetch public IP: `curl -fsSL --max-time 10 -H "Authorization: Bearer ${BEARER:-}" "https://ipinfo.io" | jq -r '.ip'`.
   - **Defect F-08:** `-H "Authorization: Bearer "` is sent even when `BEARER` is unset or empty.
   - If curl fails or `.ip` is empty/`null`: notify `/fail` and exit `1`.
4. Leak/mismatch check: if `target_ip == express_ip`, notify `/fail`, run `expressvpnctl disconnect` and `expressvpnctl connect "${SERVER:-smart}"`, and exit `1`.
5. Otherwise notify `https://hc-ping.com/${HEALTHCHECK}` (empty suffix) and exit `0`.

---

## 7. SOCKS5 Proxy Options and Semantics (`files/start.sh`)

- Enabled only when `SOCKS == "on"`.
- `SOCKS_USER` and `SOCKS_PASS` normalize case-insensitive `"none"` to `""`. Setting only one of `SOCKS_USER`/`SOCKS_PASS` logs an error and exits `1`.
- Argument mapping to `microsocks`:
  - `SOCKS_LOGS=false` -> `-q`
  - `SOCKS_AUTH_ONCE=true` -> `-1`
  - non-empty `SOCKS_WHITELIST` -> `-w <SOCKS_WHITELIST>`
  - non-empty `SOCKS_USER` -> `-u <user> -P <pass>`
  - always -> `-i ${SOCKS_IP:-0.0.0.0} -p ${SOCKS_PORT:-1080}`
- **Defect F-02:** `microsocks` requires `-u`/`-P` whenever `-1` or `-w` is used (`-1/-w options must be used together with user/pass`), but `start_socks_proxy` launches `microsocks "${args[@]}" &` without validating that credentials are set and without checking the background PID's exit status.
- **Defect F-03:** `microsocks` supports `-0` to scrub `-u`/`-P` credentials from process argv after parsing, but `start_socks_proxy` does not pass `-0`, leaving `SOCKS_PASS` visible in `ps`/`/proc/<pid>/cmdline`.
- Upstream `microsocks` semantics: `-w` lists source IPs allowed to bypass auth; `-1` caches authentication per source IP.

---

## 8. Confirmed Defect Traceability Matrix

| Finding | Area | Baseline Characterization Coverage | Planned Fix Owner |
| :--- | :--- | :--- | :--- |
| `F-01` | Control API fails open when `AUTH_CONFIG` missing & no env role | Expected-failure test in `tests/runtime_characterization_test.sh` | E04 story 4.2 |
| `F-02` | SOCKS `-1`/`-w` without credentials launches broken `microsocks` silently | Expected-failure test in `tests/runtime_characterization_test.sh` | E03 story 3.1 |
| `F-03` | SOCKS passes `-u`/`-P` without `-0` argv scrubbing | Expected-failure test in `tests/runtime_characterization_test.sh` | E03 story 3.2 |
| `F-04` | Control API non-numeric `Content-Length` crashes handler without response | Expected-failure test in `tests/runtime_characterization_test.sh` | E04 story 4.1 |
| `F-05` | Control API `/v1/dnsleak` invalid JSON yields empty `200 OK` / crash | Expected-failure test in `tests/runtime_characterization_test.sh` | E04 story 4.1 |
| `F-06` | Metrics stale `/tmp/expressvpn-metrics.lock` freezes state updates | Expected-failure test in `tests/runtime_characterization_test.sh` | E05 story 5.1 |
| `F-07` | Control API TOML `roles = []` produces blank Basic auth role | Expected-failure test in `tests/runtime_characterization_test.sh` | E04 story 4.2 |
| `F-08` | Healthcheck sends empty `Authorization: Bearer ` when `BEARER` unset | Expected-failure test in `tests/runtime_characterization_test.sh` | E05 story 5.2 |
| `F-09` | `expressbuild.sh load` runs `docker system prune -a -f --volumes` | Documented & asserted in `tests/expressbuild_test.sh` | E06 story 6.2 |
| `F-10` | Lifecycle/network: timeout continues, reconnect drops LAN routes, fixed target overrides `/v1/disconnect`, DNS whitelist UDP-only | Expected-failure tests in `tests/runtime_characterization_test.sh` | E02 stories 2.1/2.2 |
| `F-11` | Metrics `operstate=unknown` -> `0`, `/metrics` path mismatch, rate metrics undocumented | Preserved + documented baseline tests in `tests/runtime_characterization_test.sh` | E05 story 5.1/5.3 |
| `F-12` | Unpinned `microsocks` master clone and `curl \| sh` installer | Documented in baseline; Dockerfile static inspection | E06 story 6.1 |
| `F-13` | Missing runtime tests in CI + `shellcheck` warnings/notes | Addressed via `tests/runtime_characterization_test.sh`; CI integration in E06 | E01 story 1.2 / E06 story 6.3 |

---

## 9. Running Characterization Tests

Run standalone without credentials, TUN device, `NET_ADMIN`, or external network:

```bash
bash tests/runtime_characterization_test.sh
```

Existing build/smoke unit tests:

```bash
bash tests/expressbuild_test.sh
bash tests/smoke_test_test.sh
```
