#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
script="$repo_root/scripts/smoke-test.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/bin"

cat >"$tmp/bin/docker" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$@" >>"${DOCKER_LOG:?}"
if [[ "${FAKE_DOCKER_EXIT:-0}" != "0" ]]; then
  echo "FAIL: uname-m: expected aarch64, got x86_64" >&2
  exit "$FAKE_DOCKER_EXIT"
fi
echo "all smoke checks passed for fake"
EOF
chmod +x "$tmp/bin/docker"

run_smoke() {
  local env_version="$1" docker_exit="$2"
  shift 2
  : >"$tmp/docker.log"
  set +e
  if [[ "$env_version" == "__unset__" ]]; then
    env -u EXPRESSVPN_VERSION PATH="$tmp/bin:$PATH" DOCKER_LOG="$tmp/docker.log" \
      FAKE_DOCKER_EXIT="$docker_exit" "$script" "$@" >"$tmp/out" 2>&1
  else
    env EXPRESSVPN_VERSION="$env_version" PATH="$tmp/bin:$PATH" DOCKER_LOG="$tmp/docker.log" \
      FAKE_DOCKER_EXIT="$docker_exit" "$script" "$@" >"$tmp/out" 2>&1
  fi
  rc=$?
  set -e
}

fail() {
  printf 'not ok - %s\n' "$1"
  printf '%s\n' '--- output ---'
  cat "$tmp/out"
  printf '%s\n' '--- docker log ---'
  cat "$tmp/docker.log"
  exit 1
}

pass() {
  printf 'ok - %s\n' "$1"
}

assert_status() {
  [[ "$rc" -eq "$1" ]] || fail "$2 (status $rc, expected $1)"
}

assert_output_contains() {
  grep -Fq -- "$1" "$tmp/out" || fail "$2 (missing output: $1)"
}

assert_docker_arg() {
  grep -Fxq -- "$1" "$tmp/docker.log" || fail "$2 (missing docker argument: $1)"
}

assert_docker_called() {
  [[ -s "$tmp/docker.log" ]] || fail "$1 (docker was not called)"
}

assert_docker_not_called() {
  [[ ! -s "$tmp/docker.log" ]] || fail "$1 (docker should not have been called)"
}

# Default ARM64 invocation maps platform and ExpressVPN 14.4 series checks.
run_smoke "__unset__" 0 test-image:tag linux/arm64
assert_status 0 "ARM64 smoke invocation succeeds"
assert_docker_called "ARM64 smoke invocation calls docker"
assert_docker_arg "run" "docker run is used"
assert_docker_arg "--rm" "container is removed after the smoke test"
assert_docker_arg "--platform" "docker receives an explicit platform"
assert_docker_arg "linux/arm64" "docker receives linux/arm64"
assert_docker_arg "SMOKE_PLATFORM=linux/arm64" "platform is passed to container checks"
assert_docker_arg "SMOKE_EXPECTED_UNAME=aarch64" "arm64 expects aarch64 uname"
assert_docker_arg "SMOKE_EXPECTED_MACHINE=183" "arm64 expects ELF machine 183"
assert_docker_arg 'SMOKE_VERSION_PATTERN=^14\.4([.+]|$)' "default version pattern checks 14.4"
assert_docker_arg "--entrypoint" "entrypoint is overridden"
assert_docker_arg "/bin/bash" "container checks run in bash"
assert_docker_arg "test-image:tag" "target image is passed to docker"
assert_docker_arg "-c" "container check script is passed"
pass "ARM64 invocation maps platform and default version checks"

# AMD64 invocation maps platform and optional exact ExpressVPN version.
run_smoke "__unset__" 0 test-image:tag linux/amd64 14.4.0.16799
assert_status 0 "AMD64 smoke invocation with expected version succeeds"
assert_docker_arg "linux/amd64" "docker receives linux/amd64"
assert_docker_arg "SMOKE_EXPECTED_UNAME=x86_64" "amd64 expects x86_64 uname"
assert_docker_arg "SMOKE_EXPECTED_MACHINE=62" "amd64 expects ELF machine 62"
assert_docker_arg 'SMOKE_VERSION_PATTERN=^14[.+]4[.+]0[.+]16799([^0-9]|$)' "expected version pattern accepts dot or plus separators"
pass "AMD64 invocation maps platform and exact ExpressVPN version"

# EXPRESSVPN_VERSION env supplies the optional expected version.
run_smoke "14.4.0.16799" 0 test-image:tag linux/arm64
assert_status 0 "EXPRESSVPN_VERSION env succeeds"
assert_docker_arg 'SMOKE_VERSION_PATTERN=^14[.+]4[.+]0[.+]16799([^0-9]|$)' "env version is passed to container checks"
pass "EXPRESSVPN_VERSION env sets expected version"

# Invalid expected versions are rejected before docker runs.
run_smoke "__unset__" 0 test-image:tag linux/arm64 "14.4/16799"
assert_status 1 "invalid expected version is rejected"
assert_output_contains "Invalid ExpressVPN version '14.4/16799'" "invalid version error names the value"
assert_docker_not_called "invalid version does not invoke docker"
pass "invalid expected version is rejected"

# Unsupported platforms are rejected before docker runs.
run_smoke "__unset__" 0 test-image:tag linux/arm/v7
assert_status 1 "unsupported smoke platform is rejected"
assert_output_contains "Unsupported platform 'linux/arm/v7'" "unsupported platform error names the value"
assert_docker_not_called "unsupported platform does not invoke docker"
pass "unsupported smoke platform is rejected"

# Missing arguments print usage.
run_smoke "__unset__" 0 test-image:tag
assert_status 1 "missing platform prints usage and fails"
assert_output_contains "Usage:" "usage is printed for missing arguments"
assert_docker_not_called "missing arguments do not invoke docker"
pass "missing platform prints usage"

# Container failure is propagated with a docker-run failure marker.
run_smoke "__unset__" 1 test-image:tag linux/arm64
assert_status 1 "container smoke failure fails the script"
assert_output_contains "FAIL: uname-m: expected aarch64, got x86_64" "container failure output is shown"
assert_output_contains "FAIL: docker-run" "host script reports the failed container run"
pass "container failure is propagated"

printf 'all smoke-test.sh tests passed\n'
