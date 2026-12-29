# ADR: Runtime Selection for ExpressVPN Container Modernization

- **Date:** 2026-12-29
- **Status:** Accepted (owner-delegated sign-off recorded 2026-12-29 in the Homelab/meta initiative plan, Meta PR #455)
- **Repository:** `Misioslav/expressvpn` (evaluated at commit `580c4f2b4b270e6a8d4a66ed718ce22c7243c4aa`)
- **Tracking reference:** <https://gitea.maykel.me/Homelab/meta/issues/440>
- **Prototype:** [prototype/runtime-spike/](../../prototype/runtime-spike/)

## Context

The container currently runs 1,829 lines of Bash scripts under `files/` (plus `expressbuild.sh`, `scripts/smoke-test.sh`, and two shell tests) coordinating `expressvpnctl`, `microsocks`, `busybox httpd`, `socat`, `jq`, `iptables`, `ip`, `curl`, and an inline `python3` snippet for TOML auth parsing. Static review and local reproductions identified multiple correctness and security issues in the shell runtime: fail-open control API auth when config is missing, unvalidated/unsupervised `microsocks` launches, crashing `Content-Length` arithmetic, empty `200 OK` responses on helper failures, non-recoverable `mkdir` metrics locks, empty `Authorization: Bearer ` headers in healthchecks, and uncoordinated reconnect/control-API state.

Before rebuilding the supervision, SOCKS, control API, metrics, and healthcheck layers, this spike evaluates five candidate runtimes against explicit criteria and validates the four critical paths in a container without an ExpressVPN account, credentials, TUN device, or external network access.

## Measured Baseline Footprint (`misioslav/expressvpn:latest-arm64`)

Inspected directly inside the cached `linux/arm64` image (`399,720,444` bytes / ~400 MB total, `/opt/expressvpn` = 200M):

- Base OS: Debian `13.8` (`trixie-slim`), kernel `aarch64`
- `/bin/sh` -> `/usr/bin/dash` (`275` KiB installed)
- `bash` `5.2.37(1)-release` (`7,359` KiB installed)
- `python3` `3.13.5` with stdlib `tomllib` working:
  - `libpython3.13-stdlib` (`10,511` KiB) + `python3.13-minimal` (`6,613` KiB) + `libpython3.13-minimal` (`5,468` KiB) + `python3.13` (`830` KiB) + `python3-minimal` (`112` KiB) + `python3` (`83` KiB) = **`23,617` KiB (~23.1 MiB)** already installed
  - `python3-tomli` `2.2.1-2+b1` (`668` KiB) — **redundant** on Python 3.13 because stdlib `tomllib` is present
  - `du -sh`: `/usr/lib/python3.13` = `29M`, `/usr/bin/python3.13` = `6.4M` (includes bytecode)
- Replaceable legacy control/metrics tools currently installed:
  - `socat` `1.8.0.3` (`1,917` KiB)
  - `busybox` `1.37.0` (`967` KiB)
  - `jq` `1.7` (`161` KiB)
  - Combined: **`3,045` KiB (~3.0 MiB)** (+ `668` KiB if `python3-tomli` is removed)
- `microsocks` binary: `/usr/local/bin/microsocks` (`68K`), supports `-0`, `-1`, `-w`, `-u`, `-P`, `-i`, `-p`, `-q`, `-t`, `-b`

## Candidate Comparison

| Criterion | POSIX `sh` (`dash`) | Bash (hardened) | **Python 3 (stdlib)** *(recommended)* | Go (static binary) | Rust (static/glibc binary) |
| --- | --- | --- | --- | --- | --- |
| **Container footprint & dependencies** | `0` added (`dash` `275` KiB already installed); still needs `jq` (`161` KiB), `socat` (`1,917` KiB), `busybox` (`967` KiB), and `python3` for TOML | `0` added (`bash` `7,359` KiB already installed); still needs `jq`, `socat`, `busybox`, and `python3`/`tomli` | **`0` added** (`python3` `3.13.5` + `tomllib` already installed, `~23.1` MiB); can drop `socat`/`busybox`/`jq`/`python3-tomli` (`~3.6` MiB) in follow-up; zero pip deps | Small runtime (`~7–12` MiB single binary), can drop `python3` (`~23.1` MiB), `socat`, `busybox`, `jq` later; adds Go builder stage + pinned TOML dep | Smallest added binary (`~3–6` MiB), can drop `python3`, `socat`, `busybox`, `jq` later; adds large Rust builder stage + Cargo crates/vendoring |
| **Cross-arch build (`linux/amd64`, `linux/arm64`)** | Trivial (pure script); relies on Debian packages for `jq`/`socat`/`busybox` | Trivial (pure script); relies on Debian packages for `jq`/`socat`/`busybox` | **Trivial**: pure `.py` files, identical behavior on both Debian trixie arches; no compilation or cross-linker; verified on both `aarch64` and `x86_64` | Good (`GOOS=linux GOARCH=amd64/arm64`), but requires adding toolchain/buildx stage and vendored/checksummed module cache | Higher friction: requires cross-compilation toolchain, linker/sysroot or per-arch native runners, and Cargo vendor cache |
| **Supervision & signals** | Poor: no structured state, no background-job health map, fragile `trap`/wait semantics | Weak: ad-hoc `&` jobs, subshell PID leaks, no restart backoff, fixed `target` isolated from control API | **Strong**: `subprocess.Popen`, `poll()`/`wait()`, bounded backoff, `signal` handlers, `threading.Event` shutdown, PID reaping, shared in-process state | Very strong: goroutines, `os/exec`, `context`, `os/signal`, channels | Very strong: `std::process`/`tokio`, `nix`/signal handling; steepest boilerplate for a small supervisor |
| **HTTP / JSON / TOML handling** | Very poor: external `jq`/`socat`/`awk`/`dd`; no safe HTTP parser | Poor: current `control-server.sh` crashes on `Content-Length: abc`, spawns `--handle` per request via `socat`, shells out to `python3` for TOML and `jq` for JSON | **Strong**: stdlib `http.server`/`ThreadingHTTPServer`, `json`, `tomllib` (3.11+); bounded reads, typed validation, single in-process listener (no per-request fork) | Very strong: `net/http` (production-grade timeouts/limits) + `encoding/json`; requires third-party TOML package (not in stdlib) | Strong with ecosystem crates (`hyper`/`axum`, `serde_json`, `toml`), zero stdlib HTTP/JSON/TOML |
| **Security** | High risk of quoting, injection, and arithmetic bugs; relies on subprocess pipelines | High risk: `set -e` traps, Bash arithmetic injection/crash (`(( content_length > 0 ))`), fragile auth fallback, argv leaks | **Good**: `hmac.compare_digest`, strict header/body limits, explicit fail-closed auth, no shell interpolation (`shell=False` argv lists), predictable exceptions | **Very strong**: static typing, memory safety, hardened `net/http`, `crypto/subtle`, single minimal binary attack surface | **Very strong**: memory + type safety, minimal runtime attack surface; higher audit cost for third-party async/HTTP crates |
| **Testability** | Difficult: requires mocking CLI binaries and spawning subshells | Difficult: existing CI only tests `expressbuild.sh` and `smoke-test.sh`; no tests for `files/*.sh` | **Strong**: stdlib `unittest`/`http.client`/`tempfile` with no network/secrets; fast local + CI execution; easy to mock `expressvpnctl`/`iptables`/`ip` | Strong: `go test`, `httptest`, race detector; requires Go toolchain in dev/CI | Strong: `cargo test`; slower compile times in CI across two architectures |
| **Maintainability** | Poor: migrating *backwards* from Bash removes arrays, `[[ ]]`, and string ops | Poor: existing 1,829 LOC of Bash already exhibits subtle `set -e` and quoting defects | **Strong**: single readable language for supervisor, control API, metrics, healthcheck, and SOCKS control; already present in repo (`control-server.sh` embeds Python) | Moderate-good: clean once written, but adds a new language/toolchain to a shell-and-Python repo; `go` is not installed on the local workstation | Weak fit for scope: highest cognitive/build overhead for a ~200-req/day local VPN control plane |
| **Migration cost** | High (full rewrite into a weaker language) | Low for isolated bug fixes, high to reach reliable architecture | **Moderate / lowest strategic cost**: incremental module-by-module rewrite into existing image runtime; zero Dockerfile toolchain changes | High: rewrite + new multi-stage build + CI changes + third-party dep pinning + contributor onboarding | Very high: full rewrite + heavy build pipeline + vendoring + slower iteration |

*Note on local workstation tooling observed during spike:* `python3`, `bash`, `sh`, `jq`, `docker`, and `gh` are installed; `go`, `cargo`, and `rustc` are not installed.

## Prototype Scope and Results

The non-production prototype lives at [prototype/runtime-spike/runtime_spike.py](../../prototype/runtime-spike/runtime_spike.py) and uses Python 3 stdlib only (no pip dependencies, no network, no TUN device, no ExpressVPN account, dummy credentials only). It is executed with [prototype/runtime-spike/run_in_container.sh](../../prototype/runtime-spike/run_in_container.sh) using `--network none --read-only --tmpfs /tmp:rw,exec,size=32m`.

### Re-run commands

```bash
# Syntax checks
python3 -m py_compile prototype/runtime-spike/runtime_spike.py
bash -n prototype/runtime-spike/run_in_container.sh

# linux/arm64 — actual existing ExpressVPN container (all 4 paths incl. real microsocks)
bash prototype/runtime-spike/run_in_container.sh misioslav/expressvpn:latest-arm64 linux/arm64

# linux/amd64 — Python 3.13 slim trixie container (paths a-c + SOCKS preflight validation)
bash prototype/runtime-spike/run_in_container.sh python:3.13-slim-trixie linux/amd64
```

### Observed output — `linux/arm64` (`misioslav/expressvpn:latest-arm64`, Python `3.13.5`)

Exit code: `0` (`overall_ok: true`). Key JSON output:

```json
{
  "python": "3.13.5",
  "platform": "Linux-7.2.12-orbstack-00394-gbecdd6130068-aarch64-with-glibc2.41",
  "machine": "aarch64",
  "checks": {
    "supervision": {
      "ok": true,
      "supervisor_exit": 0,
      "shutdown_ms": 13.6,
      "crash_detected_rc42": true,
      "restarted_after_backoff": true,
      "clean_child_exit": true,
      "pid_file_removed": true,
      "event_count": 8
    },
    "http": {
      "ok": true,
      "cases": {
        "missing_config": { "status": 503, "error": "auth_not_configured" },
        "empty_roles": { "status": 503, "error": "auth_not_configured" },
        "invalid_toml": { "status": 503, "error": "auth_not_configured" },
        "unauth_rejected": { "status": 401, "error": "authentication_required" },
        "auth_ok": { "status": 200, "body": { "status": "ok" } },
        "route_forbidden": { "status": 403, "error": "forbidden" },
        "bad_content_length": { "status": 400, "error": "invalid_content_length" },
        "oversized_body": { "status": 413, "error": "payload_too_large" },
        "dnsleak_bad_json": { "status": 502, "error": "upstream_invalid_json" },
        "connect_ok": { "status": 200, "body": { "status": "accepted", "server": "smart" } },
        "wrong_method": { "status": 405, "error": "method_not_allowed" },
        "explicit_none": { "status": 200, "body": { "status": "ok" } }
      }
    },
    "metrics": {
      "ok": true,
      "scrape1_stale_and_corrupt": {
        "lock_acquired": true,
        "recovered_stale_lock": true,
        "recovered_corrupt_state": true,
        "state_changes": 1,
        "rx_rate": 0.0
      },
      "scrape2_rate_and_transition": {
        "lock_acquired": true,
        "recovered_stale_lock": false,
        "recovered_corrupt_state": false,
        "state_changes": 2,
        "rx_rate": 200.0
      },
      "scrape3_live_lock_respected": {
        "lock_acquired": false,
        "recovered_stale_lock": false,
        "recovered_corrupt_state": false,
        "state_changes": 2,
        "rx_rate": 100.0
      },
      "sample_line_count": 8,
      "leftover_tmp_files": []
    },
    "microsocks": {
      "ok": true,
      "validation_errors": {
        "auth_once_no_creds": "SOCKS_AUTH_ONCE=true requires SOCKS_USER and SOCKS_PASS",
        "whitelist_no_creds": "SOCKS_WHITELIST requires SOCKS_USER and SOCKS_PASS",
        "half_creds": "SOCKS_USER and SOCKS_PASS must both be set, or neither"
      },
      "fail_auth_once_without_creds": {
        "returncode": 1,
        "stderr": "error: -1/-w options must be used together with user/pass"
      },
      "fail_whitelist_without_creds": {
        "returncode": 1,
        "stderr": "error: -1/-w options must be used together with user/pass"
      },
      "with_dash_zero": {
        "running": true,
        "cmdline_repr": "'/usr/local/bin/microsocks                                                            '",
        "contains_user": false,
        "contains_pass": false,
        "contains_ip_or_port": false,
        "tcp_listen_ok": true
      },
      "without_dash_zero": {
        "running": true,
        "cmdline_repr": "'/usr/local/bin/microsocks -u            -P                  -i 127.0.0.1 -p 53811 '",
        "contains_user": false,
        "contains_pass": false,
        "contains_ip_or_port": true,
        "tcp_listen_ok": true
      }
    }
  },
  "overall_ok": true
}
```

### Observed output — `linux/amd64` (`python:3.13-slim-trixie`, Python `3.13.18`, OrbStack `x86_64` emulation)

Exit code: `0` (`overall_ok: true`). All three pure-Python checks (`supervision`: `shutdown_ms: 46.5`, `http`: all 12 cases passed, `metrics`: stale/corrupt recovery + live-lock respect passed) and the `microsocks` preflight validation checks passed identically.

**Platform limitation documented:** No pre-built `linux/amd64` ExpressVPN image was cached locally during this spike, and rebuilding the production `Dockerfile` is out of scope. Therefore, on `linux/amd64` the prototype explicitly recorded:

```json
"microsocks": {
  "ok": true,
  "skipped_binary": "microsocks binary not present in this container",
  "validation_errors": { ... }
}
```

Real `microsocks` binary execution on `linux/amd64` remains covered by CI build+smoke (and E03/E06 regression tests inside the built `linux/amd64` image).

### Empirical findings from the prototype

1. **`microsocks -0` vs omitting `-0`:** In the compiled `microsocks` build inside `misioslav/expressvpn:latest-arm64`, `-u`/`-P` *values* are already overwritten in `/proc/<pid>/cmdline` after argument parsing even without `-0`, **but** `-i`, `-p`, and flags remain visible. Passing `-0` scrubs **all** command-line arguments (`'/usr/local/bin/microsocks                                                            '`). We should still pass `-0` unconditionally and keep preflight validation before spawning (plus note the brief startup race window between `execve` and `zero_arg` in `main()`).
2. **`microsocks` silent-failure modes confirmed:** Both `-1` and `-w 127.0.0.1` without `-u`/`-P` exit with `returncode: 1` and `error: -1/-w options must be used together with user/pass`.
3. **Auth ordering nuance caught during prototyping:** Checking authorization *before* HTTP method dispatch ensures unauthorized clients receive `403 forbidden` rather than learning whether another method exists on an endpoint (`405 method_not_allowed` is returned only when the caller is authorized for that `METHOD /path`).
4. **Startup readiness race caught during prototyping:** Sending `SIGTERM` immediately after `Popen` can terminate a child before its Python signal handler is registered; production supervision should tolerate both clean `SIGTERM` exit and signal termination, and tests must synchronize on a readiness signal.
5. **Redundant package:** `python3-tomli` (`668` KiB) is redundant on `debian:trixie-slim` because Python `3.13` ships `tomllib` in stdlib.

## Decision (Recommended)

**Select Python 3 (stdlib only, zero third-party pip dependencies)** as the target runtime for the ExpressVPN container modernization (E02–E06).

Key reasons:

1. **Zero new runtime dependencies or image bloat:** Python `3.13.5` with `tomllib` is already installed in `debian:trixie-slim` and used by `control-server.sh` today.
2. **Lowest-risk cross-architecture parity:** Pure Python modules run identically on `linux/amd64` and `linux/arm64` without adding a compiler stage, cross-linker, or vendored dependency graph.
3. **Best fit for the problem size:** Replaces Bash + `socat` + `busybox httpd` + `jq` with one maintainable, testable runtime handling supervision, signals, HTTP/JSON/TOML, metrics, healthcheck, and SOCKS control in ~500–1,200 lines of stdlib code.
4. **Proven in the container:** All four critical paths (supervision/signals, strict HTTP + fail-closed auth, metrics atomic state + stale-lock recovery, and `microsocks` validation/`-0`/failure detection) passed inside `misioslav/expressvpn:latest-arm64` and (excluding the absent `microsocks` binary) in `linux/amd64` `python:3.13-slim-trixie`.

### Rejected Options

- **POSIX `sh` (`dash`):** Rejected because migrating backwards from Bash would remove arrays, string ops, and `set -o pipefail` while keeping external `jq`/`socat`/`busybox`/`python3` dependencies. It worsens maintainability and security.
- **Bash (hardened in place):** Rejected as the long-term target because HTTP parsing, JSON/TOML handling, concurrency, atomic state, and service supervision remain fragile without external daemons/forks. Acceptable only for small standalone fixes (such as build-script safety) outside the runtime rewrite.
- **Go (single static binary):** Rejected for this initiative because it introduces a new toolchain/builder stage, a third-party TOML dependency to pin/vendor, and a full cross-arch build pipeline change for a low-traffic local control plane where Python 3 is already present. It remains the strongest fallback if future requirements demand removing Python from the image or high-throughput HTTP/SOCKS handling.
- **Rust (single binary):** Rejected due to highest implementation, cross-compilation, vendoring, and CI compile-time overhead with no proportionate benefit over Python 3 or Go for this control plane.

## Consequences

### Positive

- One runtime language for supervisor, control API, metrics exporter, healthcheck, and SOCKS lifecycle.
- Direct, credential-free `unittest` coverage in CI for every module on both architectures.
- Eliminates per-request `socat --handle` forks, `jq` pipelines, `dd` body reads, and stale `mkdir` locks.
- Potential future footprint reduction of ~3.6 MiB by removing `socat`, `busybox`, `jq`, and `python3-tomli` once all shell callers are migrated (and no live dependency remains).

### Negative / Trade-offs

- Keeps Python 3 (`~23.1` MiB installed) in the image rather than reducing to a single static binary.
- `http.server.ThreadingHTTPServer` is not hardened for hostile public-internet traffic; the control API must enforce explicit socket timeouts, request-line/header/body limits, concurrency bounds, and remain intended for trusted/internal/authenticated networks.
- **Deliberate breaking security change (E04):** Enabling `CONTROL_SERVER=on` without a valid auth config or explicit `CONTROL_AUTH_TYPE=none` fails closed with a `500` JSON configuration error (or refuses to start) instead of exposing an unauthenticated control API.

## Migration and Rollback Approach

1. **Baseline first (E01 1.2):** Lock current env vars, entrypoint, API shapes, metrics names, healthcheck behavior, and independent tag sets (`latest`/version for `linux/amd64`; `latest-arm64`/`<version>-arm64` for `linux/arm64`) with credential-free characterization tests before replacing runtime scripts.
2. **Incremental replacement (E02–E05):** Land small PRs per epic/story inside `Misioslav/expressvpn` preserving env var names/defaults, `ENTRYPOINT` compatibility (either keeping `/bin/bash /expressvpn/start.sh` as a tiny `exec python3 -m ...` shim or documenting the entrypoint transition), `/opt/expressvpn/etc` session volume layout, and mounted `/expressvpn/config.toml`.
3. **Rollback:** Revert the owning PR(s) and republish the prior tag; existing image tags and mounted volumes/configs remain compatible across rollback. Never force-push or overwrite one architecture's tag with the other.

## Follow-up Constraints

- **No third-party pip packages** at build time or runtime (Python 3 stdlib only, including `tomllib` on Python 3.13+).
- **No production behavior changes in E01 1.1:** `Dockerfile`, `files/*`, `expressbuild.sh`, and `.github/workflows/build.yml` remain untouched in this spike.
- **SOCKS hardening (E03):** Keep `microsocks` (do not reimplement SOCKS5 in Python); validate `-1`/`-w` credential requirements before launch, pass `-0`, supervise exit status, and test real `microsocks` binary behavior on both architectures in CI.
- **Control API (E04):** Enforce fail-closed auth (`CONTROL_AUTH_TYPE=none` explicit opt-in), strict header/body/timeout limits, JSON error responses on all paths, and constant-time credential comparisons.
- **Supply chain & build safety (E06):** Pin `microsocks` and `cloudflare-speed-cli` with checksums/commits, remove destructive `docker system prune -a -f --volumes` from `expressbuild.sh`, run full Python + shell tests on PRs without secrets, and complete manual live VPN/SOCKS acceptance before release.
- **Keep `/bin/bash` shim / `jq` / `busybox` / `socat`** until every script and CI smoke check stops invoking them (verify `files/dnsleaktest.sh`, `files/uname.sh`, `scripts/smoke-test.sh`).
- **Owner sign-off:** Recorded 2026-12-29 in the Homelab/meta initiative plan (Meta PR #455) as owner-delegated sign-off for Python 3 stdlib only with fail-closed control auth, `microsocks` retained with `-0`/validation/supervision, and the documented breaking migration (`CONTROL_AUTH_TYPE=none` required for anonymous access).
