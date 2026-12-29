# Third-Party Dependency Provenance and Pinned Inputs

Tracking reference: <https://gitea.maykel.me/Homelab/meta/issues/440>

This document records the pinned upstream sources, release versions, immutable
commit references, and SHA-256 checksums used by [`Dockerfile`](../Dockerfile)
to build the `linux/amd64` and `linux/arm64` container images.

None of these values are secrets; they are public build metadata. Both
architectures build from the same pinned ExpressVPN version and verified
third-party inputs.

## Summary

| Component | Upstream Repository / Source | Pinned Ref / Version | Architectures | Checksum Verification |
| --- | --- | --- | --- | --- |
| `microsocks` | `https://github.com/rofl0r/microsocks` | commit `c43465543bb79628e9b401c225d2641518729283` | `linux/amd64`, `linux/arm64` (built from source) | `sha256sum -c -` against pinned tarball hash |
| `cloudflare-speed-cli` | `https://github.com/kavehtehrani/cloudflare-speed-cli` | release `1.1.0` | `linux/amd64`, `linux/arm64` (official musl tarballs) | `sha256sum -c -` against upstream-published SHA-256 |
| ExpressVPN Linux universal installer | `https://www.expressvpn.works/clients/linux/` | `EXPRESSVPN_VERSION=14.4.0.16799` | `linux/amd64`, `linux/arm64` | Official HTTPS payload URL (unchanged) |

## `microsocks`

- **Repository:** <https://github.com/rofl0r/microsocks>
- **Pinned commit:** `c43465543bb79628e9b401c225d2641518729283` (`2026-12-12T20:11:13Z`, `"unix socket mode: dont log junk bytes"`)
- **Archive URL:** `https://github.com/rofl0r/microsocks/archive/c43465543bb79628e9b401c225d2641518729283.tar.gz`
- **SHA-256:** `2c88e77fc76bd0d82794655e808ab124e4db9c7648ec67d94d392949eaf86292`
- **Build args:** `MICROSOCKS_COMMIT`, `MICROSOCKS_SHA256`, `MICROSOCKS_URL`

### Why a commit pin instead of `v1.0.5`

The latest upstream tag `v1.0.5` (`98421a21c4adc4c77c0cf3a5d650cc28ad3e0107`,
`2025-02-07`) predates the `-0` zero-argv credential-scrubbing flag added in
commit `3f92d37377a67f74935a429761ff5016cf4da0ae` (`2026-12-06`). The runtime
hardening baseline expects `-0` support (already present in the pre-pin build),
so `Dockerfile` pins the reviewed immutable commit
`c43465543bb79628e9b401c225d2641518729283` instead of cloning `master`.

### Checksum provenance

`rofl0r/microsocks` does not publish detached SHA-256 checksums for commit
archives. The recorded SHA-256 was computed locally after downloading the
immutable commit archive over HTTPS from GitHub on `2026-12-29` and is verified
by `sha256sum -c -` before extraction and compilation. A mismatch fails the
Docker build.

The `microsocks-builder` stage downloads and verifies the tarball using `curl`
and `sha256sum` without installing `git`.

## `cloudflare-speed-cli`

- **Repository:** <https://github.com/kavehtehrani/cloudflare-speed-cli>
- **Pinned release tag:** `1.1.0` (published `2026-12-27T08:12:26Z`)
- **Build args:** `CLOUDFLARE_SPEED_CLI_VERSION`, `CLOUDFLARE_SPEED_CLI_SHA256_AMD64`, `CLOUDFLARE_SPEED_CLI_SHA256_ARM64`
- **Upstream checksum sources:** `sha256.sum`, per-archive `.sha256` assets, and GitHub release asset `digest` fields (all verified to match the downloaded tarballs on `2026-12-29`).

| Platform (`TARGETARCH`) | Archive Asset | SHA-256 |
| --- | --- | --- |
| `linux/amd64` (`amd64`) | `cloudflare-speed-cli-x86_64-unknown-linux-musl.tar.xz` | `d7e2fedc0e2a2fa495e07dbf7bc4dbeb10b35e22acc9d0a894a8de756065f59a` |
| `linux/arm64` (`arm64`) | `cloudflare-speed-cli-aarch64-unknown-linux-musl.tar.xz` | `fba3d432e7e380eb6120b29bc0bbc35e9b67bf1a1ea0293409e4e01e2d4a4b3e` |

`Dockerfile` selects the matching asset from `TARGETARCH` (falling back to
`dpkg --print-architecture` if `TARGETARCH` is unset), fails on unsupported
architectures, verifies the tarball with `sha256sum -c -` before extracting,
and installs the binary directly to `/usr/local/bin/cloudflare-speed-cli` with
mode `0755`. The mutable `main/install.sh | sh` installer is no longer used.

## ExpressVPN Official Payload

- **Source URL:** `https://www.expressvpn.works/clients/linux/expressvpn-linux-universal-${EXPRESSVPN_VERSION}_release.run`
- **Default version:** `EXPRESSVPN_VERSION="14.4.0.16799"`
- **Notes:** Preserved unchanged per project invariant (official upstream
  ExpressVPN installer only; no self-hosted or patched VPN client). The
  upstream universal installer URL is fetched over HTTPS and does not publish
  a separate detached SHA-256 asset alongside the download URL.

## Base Image and System Packages

- **Base image:** `debian:${DISTRIBUTION}` (`DISTRIBUTION="trixie-slim"`),
  unchanged in this task.
- System packages remain sourced from Debian `trixie` repositories via
  `apt-get`. Pinning OS base digests and Debian snapshot dates is outside this
  task's scope.

## Verification

Run the credential-free, offline provenance checks:

```bash
bash tests/provenance_test.sh
```

The test checks `Dockerfile` pins, forbids unpinned `git clone` and `curl | sh`
installers, checks parity with this document, and verifies that the checksum
verification step passes on matching digests and fails on tampered artifacts.
