#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
script="$repo_root/expressbuild.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/bin"

cat >"$tmp/bin/docker" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${DOCKER_LOG:?}"
if [[ "${1:-}" == "buildx" && "${2:-}" == "inspect" ]]; then
  if [[ "${FAKE_DOCKER_INSPECT_FAIL:-0}" == "1" ]]; then
    echo "inspect failed" >&2
    exit 1
  fi
  printf 'Name: fake\n'
  if [[ -n "${FAKE_DOCKER_PLATFORMS:-}" ]]; then
    printf 'Platforms: %s\n' "${FAKE_DOCKER_PLATFORMS}"
  fi
  exit 0
fi
if [[ "${1:-}" == "buildx" && "${2:-}" == "build" ]]; then
  if [[ "${FAKE_DOCKER_BUILD_FAIL:-0}" == "1" ]]; then
    echo "build failed" >&2
    exit 1
  fi
  exit 0
fi
exit 0
EOF

cat >"$tmp/bin/uname" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" != "-m" ]]; then
  echo "fake uname only supports -m" >&2
  exit 1
fi
printf '%s\n' "${FAKE_UNAME_M:-arm64}"
EOF

chmod +x "$tmp/bin/docker" "$tmp/bin/uname"

run_build() {
  local platform_env="$1" uname_m="$2" platforms="$3" inspect_fail="$4" build_fail="$5"
  shift 5
  : >"$tmp/docker.log"
  set +e
  if [[ "$platform_env" == "__unset__" ]]; then
    env -u PLATFORMS PATH="$tmp/bin:$PATH" DOCKER_LOG="$tmp/docker.log" \
      FAKE_UNAME_M="$uname_m" FAKE_DOCKER_PLATFORMS="$platforms" \
      FAKE_DOCKER_INSPECT_FAIL="$inspect_fail" FAKE_DOCKER_BUILD_FAIL="$build_fail" \
      "$script" "$@" >"$tmp/out" 2>&1
  else
    env PLATFORMS="$platform_env" PATH="$tmp/bin:$PATH" DOCKER_LOG="$tmp/docker.log" \
      FAKE_UNAME_M="$uname_m" FAKE_DOCKER_PLATFORMS="$platforms" \
      FAKE_DOCKER_INSPECT_FAIL="$inspect_fail" FAKE_DOCKER_BUILD_FAIL="$build_fail" \
      "$script" "$@" >"$tmp/out" 2>&1
  fi
  rc=$?
  set -e
  build_line=$(grep -F 'buildx build' "$tmp/docker.log" | tail -n 1 || true)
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

assert_build_contains() {
  grep -Fq -- "$1" <<<"$build_line" || fail "$2 (missing in build command: $1)"
}

assert_build_not_contains() {
  if grep -Fq -- "$1" <<<"$build_line"; then
    fail "$2 (unexpected in build command: $1)"
  fi
}

assert_log_contains() {
  grep -Fq -- "$1" "$tmp/docker.log" || fail "$2 (missing in docker log: $1)"
}

assert_log_not_contains() {
  if grep -Fq -- "$1" "$tmp/docker.log"; then
    fail "$2 (unexpected in docker log: $1)"
  fi
}

# Local load defaults to the host architecture and preserves CLI defaults.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo
assert_status 0 "load on arm64 host succeeds"
assert_build_contains "--platform linux/arm64" "load uses linux/arm64 on arm64 host"
assert_build_contains "--load" "default action is load"
assert_build_contains "-t test-repo/expressvpn:latest" "default tag is latest"
assert_build_contains "--build-arg EXPRESSVPN_VERSION=14.4.0.16799" "version build arg is passed"
assert_build_contains "--build-arg DISTRIBUTION=trixie-slim" "distribution build arg is passed"
assert_log_contains "system prune -a -f --volumes" "load preserves existing prune behavior"
pass "local load defaults to host architecture and preserves CLI defaults"

# Local load rejects multiple platforms before invoking buildx.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest load linux/amd64,linux/arm64
assert_status 1 "load rejects multiple platforms"
assert_output_contains "Multiple platforms are not supported with 'load'" "load rejection explains the single-platform rule"
[[ -z "$build_line" ]] || fail "load rejection does not invoke buildx build"
pass "local load rejects multiple platforms"

# A builder that lacks a requested platform fails before invoking buildx build.
run_build "__unset__" arm64 "linux/amd64" 0 0 14.4.0.16799 test-repo latest push linux/amd64,linux/arm64
assert_status 1 "push fails when the active builder lacks linux/arm64"
assert_output_contains "linux/arm64" "missing-platform error names the requested platform"
assert_output_contains "QEMU/binfmt" "missing-platform error mentions the QEMU/binfmt setup"
assert_output_contains "native ARM64 builder" "missing-platform error mentions a native ARM64 builder"
[[ -z "$build_line" ]] || fail "missing-platform error does not invoke buildx build"
pass "missing builder platform fails with actionable guidance"

# Push defaults to linux/amd64 so existing latest/version tags stay amd64-only.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest push
assert_status 0 "default push succeeds"
assert_build_contains "--platform linux/amd64" "default push builds linux/amd64"
assert_build_not_contains "linux/arm64" "default push does not include linux/arm64"
assert_build_contains "-t test-repo/expressvpn:latest" "default push keeps the latest tag"
assert_build_contains "--push" "push uses buildx push"
assert_build_not_contains "--load" "push does not load locally"
assert_log_not_contains "system prune" "push does not prune local Docker state"
pass "default push preserves linux/amd64 latest tags"

# An explicit ARM64 push targets its own tag without changing amd64 tags.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo 14.4.0.16799-arm64 push linux/arm64
assert_status 0 "explicit ARM64 push succeeds"
assert_build_contains "--platform linux/arm64" "ARM64 push builds linux/arm64"
assert_build_not_contains "linux/amd64" "ARM64 push does not include linux/amd64"
assert_build_contains "-t test-repo/expressvpn:14.4.0.16799-arm64" "ARM64 push uses its separate tag"
assert_build_contains "--push" "ARM64 push publishes to the registry"
pass "explicit ARM64 push uses a separate tag"

# PLATFORMS whitespace is normalized before calling buildx.
run_build "linux/amd64, linux/arm64" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest push
assert_status 0 "push with spaced PLATFORMS succeeds"
assert_build_contains "--platform linux/amd64,linux/arm64" "PLATFORMS whitespace is normalized"
pass "PLATFORMS whitespace is normalized"

# PLATFORMS and the fifth argument select push platforms; the argument wins.
run_build "linux/arm64" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest push
assert_status 0 "push with PLATFORMS override succeeds"
assert_build_contains "--platform linux/arm64" "PLATFORMS env selects a single push platform"
assert_build_not_contains "linux/amd64" "PLATFORMS env overrides the push default"
pass "PLATFORMS env selects push platforms"

run_build "linux/amd64" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest push linux/arm64
assert_status 0 "fifth platform argument succeeds"
assert_build_contains "--platform linux/arm64" "fifth platform argument overrides PLATFORMS"
assert_build_not_contains "linux/amd64" "fifth platform argument replaces the env value"
pass "fifth platform argument takes precedence over PLATFORMS"

# Local load on x86_64 defaults to linux/amd64.
run_build "__unset__" x86_64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo
assert_status 0 "load on x86_64 host succeeds"
assert_build_contains "--platform linux/amd64" "load uses linux/amd64 on x86_64 host"
assert_build_contains "--load" "x86_64 default uses load"
pass "local load defaults to linux/amd64 on x86_64"

# Explicit single-platform load overrides the host architecture.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest load linux/amd64
assert_status 0 "explicit linux/amd64 load on arm64 host succeeds"
assert_build_contains "--platform linux/amd64" "explicit load platform overrides host architecture"
assert_build_contains "--load" "explicit load uses --load"
pass "explicit single-platform load overrides host architecture"

# 32-bit ARM is rejected before invoking buildx.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest load linux/arm/v7
assert_status 1 "unsupported 32-bit ARM platform is rejected"
assert_output_contains "Unsupported platform 'linux/arm/v7'" "unsupported platform error names the platform"
[[ -z "$build_line" ]] || fail "unsupported platform does not invoke buildx build"
pass "unsupported 32-bit ARM platform is rejected"

# Builder inspection failures produce actionable guidance.
run_build "__unset__" arm64 "" 1 0 14.4.0.16799 test-repo
assert_status 1 "builder inspection failure aborts the build"
assert_output_contains "Unable to inspect the active buildx builder" "inspection failure identifies the builder check"
assert_output_contains "QEMU/binfmt" "inspection failure includes builder setup guidance"
[[ -z "$build_line" ]] || fail "inspection failure does not invoke buildx build"
pass "builder inspection failure aborts with guidance"

run_build "__unset__" arm64 "" 0 0 14.4.0.16799 test-repo
assert_status 1 "missing builder platform list aborts the build"
assert_output_contains "Unable to determine the active buildx builder platforms" "missing platform list is reported"
[[ -z "$build_line" ]] || fail "missing platform list does not invoke buildx build"
pass "missing builder platform list aborts with guidance"

# Invalid actions, unsupported host architectures, and missing arguments fail clearly.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo latest deploy
assert_status 1 "unsupported action is rejected"
assert_output_contains "Unsupported action 'deploy'" "unsupported action error names the action"
[[ -z "$build_line" ]] || fail "unsupported action does not invoke buildx build"
pass "unsupported action is rejected"

run_build "__unset__" sparc64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799 test-repo
assert_status 1 "unsupported host architecture is rejected"
assert_output_contains "Unsupported host architecture 'sparc64'" "unsupported host error names the architecture"
[[ -z "$build_line" ]] || fail "unsupported host architecture does not invoke buildx build"
pass "unsupported host architecture is rejected"

run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 0 14.4.0.16799
assert_status 1 "missing required arguments print usage"
assert_output_contains "Usage:" "usage is printed for missing arguments"
[[ -z "$build_line" ]] || fail "missing arguments do not invoke buildx build"
pass "missing required arguments print usage"

# Build failures propagate and do not run load cleanup.
run_build "__unset__" arm64 "linux/amd64, linux/arm64" 0 1 14.4.0.16799 test-repo
assert_status 1 "buildx build failure is propagated"
assert_output_contains "build failed" "build failure output is preserved"
[[ -n "$build_line" ]] || fail "build failure test reaches buildx build"
assert_log_not_contains "system prune" "failed load build does not prune local Docker state"
pass "build failure propagates without cleanup"

printf 'all expressbuild.sh tests passed\n'
