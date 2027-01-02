# HTTP proxy through ExpressVPN (hardened Compose example)

This example gives local clients an authenticated HTTP proxy whose traffic
leaves through the ExpressVPN tunnel:

```text
client --HTTP proxy (basic auth)--> 3proxy --SOCKS5 127.0.0.1:1080--> ExpressVPN --> Internet
```

- The ExpressVPN container runs the SOCKS5 listener with `SOCKS=on` and
  `SOCKS_IP=127.0.0.1`, so the SOCKS port exists only inside the shared
  network namespace and is never published on the host.
- The `http-proxy` (3proxy) sidecar shares that namespace with
  `network_mode: service:expressvpn`, starts only once ExpressVPN is
  healthy (`depends_on: condition: service_healthy`), and forwards to
  `socks5 127.0.0.1 1080`.
- 3proxy uses `auth strong` with a single basic-auth user rendered from
  the environment at container start. There is no unauthenticated
  fallback: startup fails fast when `HTTP_PROXY_USER` or
  `HTTP_PROXY_PASS` is unset, empty, a placeholder, or contains a space,
  `:`, quote, `#` or `\`.
- The HTTP proxy port is published on the host loopback interface only:
  `127.0.0.1:${HTTP_PROXY_PORT:-3128}:3128`. Inside the namespace 3proxy
  binds all interfaces, because Docker delivers a published port to the
  namespace's interface address rather than to loopback; the loopback
  host publish plus mandatory basic auth are the access boundary.
- The control API and Prometheus metrics stay off (`CONTROL_SERVER=off`,
  `METRICS_PROMETHEUS=off`) and their ports are not published.
- The 3proxy image is pinned by version tag and immutable manifest
  digest (`3proxy/3proxy:1.0.6.busybox@sha256:36b5…`). The busybox
  variant is used because the default image has no shell for the
  entrypoint script that renders the config from the environment.

> HTTP proxying is plain HTTP between your client and 3proxy; the
> credentials are sent as HTTP basic auth. That is acceptable on the
> default host loopback binding. Do not publish the port on a LAN or
> the Internet without an encrypted tunnel (for example SSH or a VPN)
> or a TLS-terminating proxy and firewall rules in front of it.

## Configuration

Copy [`.env.example`](.env.example) to `.env`, replace every
placeholder, and never commit `.env`.

| Variable | Required | Default | Notes |
| :--- | :--- | :--- | :--- |
| `CODE` | yes | — | ExpressVPN activation code; only needed for the first login. |
| `HTTP_PROXY_USER` | yes | — | Basic-auth username for the HTTP proxy. |
| `HTTP_PROXY_PASS` | yes | — | Basic-auth password; no whitespace, `:`, quotes, `#` or `\`. |
| `HTTP_PROXY_PORT` | no | `3128` | Host loopback port for the HTTP proxy. |
| `EXPRESSVPN_IMAGE_TAG` | no | `latest` | Tag of `misioslav/expressvpn` (for example `latest-arm64`). |
| `SERVER` | no | `smart` | ExpressVPN region ID or `smart`. |
| `PROTOCOL` | no | `lightwayudp` | `auto`, `lightwayudp`, `lightwaytcp`, `openvpnudp`, `openvpntcp` or `wireguard`. |
| `ALLOW_LAN` / `LAN_CIDR` / `WHITELIST_DNS` | no | `false` / empty / empty | Network Lock LAN/DNS options; see the [main README](../../README.md#network-lock-lan-access-and-dns-whitelist). |

`SOCKS=on`, `SOCKS_IP=127.0.0.1` and `SOCKS_PORT=1080` are fixed by the
Compose file: they are the internal hop between the two containers, not
user-facing settings.

## Usage

```bash
cd example/http-proxy
cp .env.example .env   # then edit .env and replace every placeholder
docker compose up -d
docker compose ps      # wait until expressvpn is healthy and http-proxy is running
curl -x http://<HTTP_PROXY_USER>:<HTTP_PROXY_PASS>@127.0.0.1:3128 https://example.com/ -o /dev/null -w '%{http_code}\n'
```

Requests without credentials, or with the wrong password, are rejected
by 3proxy before any forwarding to the SOCKS listener.

### Generate and rotate credentials

Generate a password that satisfies the character rules above:

```bash
openssl rand -base64 24
```

To rotate, put the new `HTTP_PROXY_USER` / `HTTP_PROXY_PASS` in `.env`
and recreate only the sidecar:

```bash
docker compose up -d http-proxy
```

The old password stops working as soon as the new 3proxy container
starts. Rotate immediately if `.env` may have been exposed, and prefer
manager-provided secrets (for example your Compose secret manager or
host environment) over a committed `.env`.

## Notes

- Session persistence: the named `expressvpn-state` volume keeps the
  ExpressVPN session under `/opt/expressvpn/etc` across recreation.
- Dependent containers sharing this network namespace must use the
  resolver from the ExpressVPN container's `/etc/resolv.conf`; see the
  shared-namespace notes in the [main README](../../README.md#ipv6-and-shared-network-namespace-scope).
- To stop and remove the stack: `docker compose down` (add `-v` only if
  you also want to drop the saved ExpressVPN session).
