#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
dockerfile="$repo_root/Dockerfile"
provenance_doc="$repo_root/docs/provenance.md"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

pass() {
  printf 'ok - %s\n' "$1"
}

fail() {
  printf 'not ok - %s\n' "$1" >&2
  exit 1
}

read_arg() {
  local name="$1" value
  value=$(sed -n "s/^ARG ${name}=\"\([^\"]*\)\"$/\1/p" "$dockerfile" | head -n 1)
  [[ -n "$value" ]] || fail "Dockerfile defines ARG ${name}"
  printf '%s' "$value"
}

sha256_file() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
  else
    fail "sha256sum or shasum is required"
  fi
}

verify_sha256_stdin() {
  local expected="$1" file="$2"
  if command -v sha256sum >/dev/null 2>&1; then
    printf '%s  %s\n' "$expected" "$file" | sha256sum -c -
  elif command -v shasum >/dev/null 2>&1; then
    printf '%s  %s\n' "$expected" "$file" | shasum -a 256 -c -
  else
    fail "sha256sum or shasum is required"
  fi
}

# 1. Required files exist.
[[ -f "$dockerfile" ]] || fail "Dockerfile exists"
[[ -f "$provenance_doc" ]] || fail "docs/provenance.md exists"
pass "Dockerfile and docs/provenance.md exist"

# 2. Forbid unpinned git clone and piped remote install scripts.
if grep -Eq 'git[[:space:]]+clone' "$dockerfile"; then
  fail "Dockerfile must not use git clone"
fi
if grep -Eq 'raw\.githubusercontent\.com/.*/(main|master)/' "$dockerfile"; then
  fail "Dockerfile must not fetch mutable main/master raw GitHub URLs"
fi
if grep -Eq '(curl|wget)[^|]*\|[[:space:]]*(ba)?sh' "$dockerfile"; then
  fail "Dockerfile must not pipe curl/wget output into a shell"
fi
pass "Dockerfile contains no git clone, mutable raw GitHub URL, or curl|sh installer"

# 3. Validate pinned build args and SHA-256 formats.
microsocks_commit=$(read_arg MICROSOCKS_COMMIT)
microsocks_sha256=$(read_arg MICROSOCKS_SHA256)
microsocks_url=$(read_arg MICROSOCKS_URL)
cf_version=$(read_arg CLOUDFLARE_SPEED_CLI_VERSION)
cf_sha256_amd64=$(read_arg CLOUDFLARE_SPEED_CLI_SHA256_AMD64)
cf_sha256_arm64=$(read_arg CLOUDFLARE_SPEED_CLI_SHA256_ARM64)
expressvpn_version=$(read_arg EXPRESSVPN_VERSION)
expressvpn_url=$(read_arg EXPRESSVPN_RUN_URL)

[[ "$microsocks_commit" =~ ^[0-9a-f]{40}$ ]] || fail "MICROSOCKS_COMMIT must be a 40-char lowercase hex commit SHA (got: $microsocks_commit)"
[[ "$microsocks_sha256" =~ ^[0-9a-f]{64}$ ]] || fail "MICROSOCKS_SHA256 must be a 64-char lowercase hex SHA-256"
[[ "$microsocks_url" == 'https://github.com/rofl0r/microsocks/archive/${MICROSOCKS_COMMIT}.tar.gz' ]] || fail "MICROSOCKS_URL must fetch the pinned commit archive"
[[ "$cf_version" =~ ^[v]?[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.]+)?$ ]] || fail "CLOUDFLARE_SPEED_CLI_VERSION must be a pinned release version (got: $cf_version)"
[[ "$cf_sha256_amd64" =~ ^[0-9a-f]{64}$ ]] || fail "CLOUDFLARE_SPEED_CLI_SHA256_AMD64 must be a 64-char lowercase hex SHA-256"
[[ "$cf_sha256_arm64" =~ ^[0-9a-f]{64}$ ]] || fail "CLOUDFLARE_SPEED_CLI_SHA256_ARM64 must be a 64-char lowercase hex SHA-256"
[[ "$cf_sha256_amd64" != "$cf_sha256_arm64" ]] || fail "amd64 and arm64 cloudflare-speed-cli checksums must differ"
[[ "$expressvpn_url" == 'https://www.expressvpn.works/clients/linux/expressvpn-linux-universal-${EXPRESSVPN_VERSION}_release.run' ]] || fail "EXPRESSVPN_RUN_URL must keep the official ExpressVPN payload URL"
pass "pinned build args and SHA-256 formats are valid"

# 4. Ensure Dockerfile enforces sha256sum -c for both third-party artifacts.
grep -Fq 'echo "${MICROSOCKS_SHA256}  /tmp/microsocks.tar.gz" | sha256sum -c -' "$dockerfile" \
  || fail "Dockerfile must verify /tmp/microsocks.tar.gz with sha256sum -c -"
grep -Fq 'echo "${cf_sha256}  ${cf_archive}" | sha256sum -c -' "$dockerfile" \
  || fail "Dockerfile must verify cloudflare-speed-cli archive with sha256sum -c -"
grep -Fq 'x86_64-unknown-linux-musl' "$dockerfile" \
  || fail "Dockerfile must map amd64 to x86_64-unknown-linux-musl"
grep -Fq 'aarch64-unknown-linux-musl' "$dockerfile" \
  || fail "Dockerfile must map arm64 to aarch64-unknown-linux-musl"
grep -Fq 'ARG TARGETARCH' "$dockerfile" \
  || fail "Dockerfile must declare ARG TARGETARCH"
grep -Fq 'Unsupported architecture:' "$dockerfile" \
  || fail "Dockerfile must fail on unsupported architectures"
pass "Dockerfile enforces sha256sum -c and explicit amd64/arm64 mapping"

# 5. Ensure Dockerfile preserves entrypoint, healthcheck, and official ExpressVPN flow.
grep -Fxq 'ENTRYPOINT ["/bin/bash", "/expressvpn/start.sh"]' "$dockerfile" \
  || fail "Dockerfile must preserve ENTRYPOINT"
grep -Fxq 'HEALTHCHECK --start-period=30s --timeout=10s --interval=2m --retries=3 CMD bash /expressvpn/healthcheck.sh' "$dockerfile" \
  || fail "Dockerfile must preserve HEALTHCHECK"
pass "Dockerfile preserves ENTRYPOINT and HEALTHCHECK"

# 6. Ensure docs/provenance.md matches every pinned value in Dockerfile.
for expected in \
  "$microsocks_commit" \
  "$microsocks_sha256" \
  "$cf_version" \
  "$cf_sha256_amd64" \
  "$cf_sha256_arm64" \
  "$expressvpn_version"; do
  grep -Fq "$expected" "$provenance_doc" || fail "docs/provenance.md is missing pinned value: $expected"
done
pass "docs/provenance.md matches Dockerfile pinned values"

# 7. Exercise checksum verification success and tampered-artifact failure (offline).
good_payload="$tmp/artifact.tar.xz"
tampered_payload="$tmp/artifact-tampered.tar.xz"
installed="$tmp/installed-bin"
printf 'valid-artifact-bytes\n' >"$good_payload"
printf 'tampered-artifact-bytes\n' >"$tampered_payload"
good_sha=$(sha256_file "$good_payload")

# Matching hash succeeds and proceeds to install step.
rm -f "$installed"
if ! (set -eu; verify_sha256_stdin "$good_sha" "$good_payload" >/dev/null 2>&1 && cp "$good_payload" "$installed"); then
  fail "valid checksum verification unexpectedly failed"
fi
[[ -f "$installed" ]] || fail "valid checksum did not install artifact"

# Tampered artifact fails verification and must not install.
rm -f "$installed"
if (set -eu; verify_sha256_stdin "$good_sha" "$tampered_payload" >/dev/null 2>&1 && cp "$tampered_payload" "$installed"); then
  fail "tampered artifact unexpectedly passed checksum verification"
fi
[[ ! -e "$installed" ]] || fail "tampered artifact must not be installed"

# Wrong expected hash fails verification and must not install.
wrong_sha="0000000000000000000000000000000000000000000000000000000000000000"
if (set -eu; verify_sha256_stdin "$wrong_sha" "$good_payload" >/dev/null 2>&1 && cp "$good_payload" "$installed"); then
  fail "mismatched expected hash unexpectedly passed verification"
fi
[[ ! -e "$installed" ]] || fail "mismatched expected hash must not install artifact"

# Also verify Dockerfile's `set -eu; cmd1; cmd2` semantics directly outside `if`.
set +e
bash -eu -c '
  printf "%s  %s\n" "$1" "$2" | (command -v sha256sum >/dev/null 2>&1 && sha256sum -c - || shasum -a 256 -c -) >/dev/null 2>&1
  cp "$2" "$3"
' _ "$wrong_sha" "$good_payload" "$installed"
tampered_rc=$?
set -e
[[ "$tampered_rc" -ne 0 ]] || fail "set -eu pipeline must exit non-zero on checksum mismatch"
[[ ! -e "$installed" ]] || fail "set -eu pipeline must not install after checksum mismatch"
pass "checksum verification passes on match and aborts before install on mismatch"

# 8. Exercise Dockerfile's arch-selection snippet offline for amd64, arm64, and invalid arch.
run_arch_case() {
  local arch="$1"
  local snippet
  snippet="
    set -eu
    TARGETARCH='${arch}'
    CLOUDFLARE_SPEED_CLI_VERSION='${cf_version}'
    CLOUDFLARE_SPEED_CLI_SHA256_AMD64='${cf_sha256_amd64}'
    CLOUDFLARE_SPEED_CLI_SHA256_ARM64='${cf_sha256_arm64}'
    arch=\"\${TARGETARCH}\"
    case \"\${arch}\" in
      amd64) cf_target='x86_64-unknown-linux-musl'; cf_sha256=\"\${CLOUDFLARE_SPEED_CLI_SHA256_AMD64}\" ;;
      arm64) cf_target='aarch64-unknown-linux-musl'; cf_sha256=\"\${CLOUDFLARE_SPEED_CLI_SHA256_ARM64}\" ;;
      *) echo \"Unsupported architecture: \${arch}\" >&2; exit 1 ;;
    esac
    printf '%s %s\n' \"\${cf_target}\" \"\${cf_sha256}\"
  "
  sh -c "$snippet"
}

amd64_out=$(run_arch_case amd64)
[[ "$amd64_out" == "x86_64-unknown-linux-musl ${cf_sha256_amd64}" ]] || fail "amd64 mapping mismatch: $amd64_out"
arm64_out=$(run_arch_case arm64)
[[ "$arm64_out" == "aarch64-unknown-linux-musl ${cf_sha256_arm64}" ]] || fail "arm64 mapping mismatch: $arm64_out"
if run_arch_case armv7 >/dev/null 2>&1; then
  fail "unsupported arch armv7 must fail"
fi
pass "architecture mapping selects expected tarball and checksum and rejects unsupported arch"

printf 'all provenance tests passed\n'
