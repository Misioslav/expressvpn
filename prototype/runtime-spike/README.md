# Runtime Spike Prototype (Non-Production)

This directory contains a **non-production** spike prototype for evaluating
Python 3 (stdlib only, zero pip dependencies) as the target runtime for
`Misioslav/expressvpn` modernization.

Nothing in this directory is imported by `Dockerfile`, `files/start.sh`, or any
production image artifact. It exists solely to provide reproducible evidence for
[docs/decisions/2026-12-29-runtime-modernization-decision.md](../../docs/decisions/2026-12-29-runtime-modernization-decision.md).

No ExpressVPN account, activation code, credentials, TUN device, or external
network access is required.

## Critical Paths Demonstrated

1. **`supervision`** — Launches a child process, detects unexpected exit,
   restarts it with bounded backoff, handles `SIGTERM` cleanly, terminates and
   reaps the child within a bounded timeout, and cleans up its PID file.
2. **`http`** — Runs a loopback-only HTTP/1.1 control server with:
   - strict request-line and header size/count limits (`400` / `431` JSON),
   - strict non-negative integer `Content-Length` parsing (rejects `abc`,
     negative, and conflicting duplicate headers with `400` JSON instead of
     crashing),
   - 64 KiB body limit (`413` JSON),
   - fail-closed auth via `tomllib` (missing file, malformed TOML, and
     `roles = []` all return `503` JSON; unauthenticated valid-config requests
     return `401` JSON; explicit `CONTROL_AUTH_TYPE=none` is required for
     anonymous access),
   - route allowlist enforcement (`403` JSON), unknown route (`404` JSON),
     wrong method (`405` JSON),
   - simulated upstream JSON parse failure returning `502` JSON (never an empty
     `200 OK`).
3. **`metrics`** — Renders Prometheus text (`text/plain; version=0.0.4`) with:
   - atomic state persistence (`tempfile` + `fsync` + `os.replace`),
   - stale-lock detection and recovery (dead PID / expired lock),
   - live-lock respect (busy timeout without corrupting state),
   - corrupt state recovery without crashing.
4. **`microsocks`** — Uses dummy credentials (`spike-user` / `spike-pass`) and
   loopback bind (`127.0.0.1`) to verify:
   - preflight validation rejects `SOCKS_AUTH_ONCE=true` or non-empty
     `SOCKS_WHITELIST` without credentials and normalizes the `NONE` sentinel,
   - launching real `microsocks -1` or `-w` without `-u`/`-P` exits non-zero
     immediately and is detected with stderr captured,
   - launching real `microsocks -0 -i 127.0.0.1 -p <free>` scrubs all args in
     `/proc/<pid>/cmdline` (contrasted with omitting `-0`), accepts TCP on
     loopback, and terminates cleanly on `SIGTERM`.
   - When `microsocks` is not installed (e.g., bare `debian:trixie-slim`), the
     check records `skipped` explicitly instead of claiming a pass.

## Re-running

Inside an existing ExpressVPN container image (tests all 4 paths including real
`microsocks`):

```bash
bash prototype/runtime-spike/run_in_container.sh misioslav/expressvpn:latest-arm64 linux/arm64
```

Inside a minimal `linux/amd64` container with Python 3 (runs paths a–c and
reports `microsocks` skipped if absent):

```bash
bash prototype/runtime-spike/run_in_container.sh python:3.13-slim-trixie linux/amd64
```

Directly with local Python 3.13+ (note `/proc/<pid>/cmdline` checks require
Linux):

```bash
python3 prototype/runtime-spike/runtime_spike.py --check all
```
