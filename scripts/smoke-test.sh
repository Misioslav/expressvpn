#!/bin/bash
set -euo pipefail

usage() {
  echo "Usage: $0 <image> <platform> [expressvpn-version]"
  echo "Platform: linux/amd64 or linux/arm64"
  echo "Version: optional expected ExpressVPN version, default checks the 14.4 series"
  exit 1
}

[[ $# -ge 2 && $# -le 3 ]] || usage

image="$1"
platform="$2"
expected_version="${3:-${EXPRESSVPN_VERSION:-}}"

if [[ -n "$expected_version" ]]; then
  if ! grep -Eq '^[0-9]+(\.[0-9]+)+$' <<<"$expected_version"; then
    echo "Invalid ExpressVPN version '${expected_version}'. Use digits separated by dots, for example 14.4.0.16799." >&2
    exit 1
  fi
  version_pattern="^$(printf '%s' "$expected_version" | sed 's/\./[.+]/g')([^0-9]|$)"
else
  version_pattern='^14\.4([.+]|$)'
fi

case "$platform" in
  linux/amd64)
    expected_uname="x86_64"
    expected_machine="62"
    ;;
  linux/arm64)
    expected_uname="aarch64"
    expected_machine="183"
    ;;
  *)
    echo "Unsupported platform '${platform}'. Use linux/amd64 or linux/arm64." >&2
    exit 1
    ;;
esac

check_script=$(cat <<'EOF'
set -uo pipefail

check_fail() {
  echo "FAIL: $1" >&2
  exit 1
}

[[ -n "${SMOKE_PLATFORM:-}" ]] || check_fail "smoke-platform: SMOKE_PLATFORM is not set"
[[ -n "${SMOKE_EXPECTED_UNAME:-}" ]] || check_fail "smoke-platform: SMOKE_EXPECTED_UNAME is not set"
[[ -n "${SMOKE_EXPECTED_MACHINE:-}" ]] || check_fail "smoke-platform: SMOKE_EXPECTED_MACHINE is not set"
[[ -n "${SMOKE_VERSION_PATTERN:-}" ]] || check_fail "smoke-platform: SMOKE_VERSION_PATTERN is not set"

actual_uname="$(uname -m)"
[[ "$actual_uname" == "$SMOKE_EXPECTED_UNAME" ]] || check_fail "uname-m: expected ${SMOKE_EXPECTED_UNAME}, got ${actual_uname}"
echo "ok - uname-m: ${actual_uname}"

elf_count=0
while IFS= read -r -d '' file; do
  magic="$(od -An -tx1 -N4 "$file" | tr -d ' \n')"
  [[ "$magic" == "7f454c46" ]] || continue
  machine_bytes="$(od -An -tu1 -j18 -N2 "$file")"
  set -- $machine_bytes
  [[ $# -eq 2 ]] || check_fail "elf-architecture: could not read ELF machine for ${file}"
  machine=$(( $1 + $2 * 256 ))
  if [[ "$machine" -ne "$SMOKE_EXPECTED_MACHINE" ]]; then
    check_fail "elf-architecture: ${file} has ELF machine ${machine}, expected ${SMOKE_EXPECTED_MACHINE}"
  fi
  elf_count=$((elf_count + 1))
done < <(find /opt/expressvpn/bin -type f -print0 | sort -z)
[[ "$elf_count" -gt 0 ]] || check_fail "elf-architecture: no ELF files found in /opt/expressvpn/bin"
echo "ok - elf-architecture: ${elf_count} ELF files have machine ${SMOKE_EXPECTED_MACHINE}"

check_expressvpn_version() {
  local check_name="$1"
  shift
  local output
  if ! output="$("$@" 2>&1)"; then
    check_fail "${check_name}: command failed: $*"
  fi
  [[ -n "$output" ]] || check_fail "${check_name}: empty version output"
  if ! grep -Eq "$SMOKE_VERSION_PATTERN" <<<"$output"; then
    check_fail "${check_name}: version output '${output}' does not match '${SMOKE_VERSION_PATTERN}'"
  fi
  echo "ok - ${check_name}: ${output}"
}

run_version_check() {
  local check_name="$1"
  shift
  local output
  if ! output="$("$@" 2>&1)"; then
    check_fail "${check_name}: command failed: $*"
  fi
  [[ -n "$output" ]] || check_fail "${check_name}: empty version output"
  echo "ok - ${check_name}: ${output}"
}

check_expressvpn_version "expressvpnctl-version" expressvpnctl --version
check_expressvpn_version "expressvpn-daemon-version" /opt/expressvpn/bin/expressvpn-daemon --version
run_version_check "cloudflare-speed-cli-version" cloudflare-speed-cli --version

microsocks_output="$(microsocks -h 2>&1 || true)"
if ! grep -qi "usage:" <<<"$microsocks_output"; then
  check_fail "microsocks-usage: usage text not found"
fi
echo "ok - microsocks-usage"

shopt -s nullglob
shell_scripts=(/expressvpn/*.sh)
shopt -u nullglob
[[ "${#shell_scripts[@]}" -gt 0 ]] || check_fail "shell-syntax: no shell scripts found in /expressvpn"
for script_file in "${shell_scripts[@]}"; do
  if ! bash -n "$script_file"; then
    check_fail "shell-syntax: bash -n failed for ${script_file}"
  fi
done
echo "ok - shell-syntax: ${#shell_scripts[@]} scripts"

for binary in \
  /opt/expressvpn/bin/expressvpnctl \
  /opt/expressvpn/bin/expressvpn-daemon \
  /opt/expressvpn/bin/expressvpn-lightway \
  /usr/local/bin/microsocks \
  /usr/local/bin/cloudflare-speed-cli; do
  [[ -e "$binary" ]] || check_fail "shared-libraries: missing binary ${binary}"
  ldd_output="$(ldd "$binary" 2>&1 || true)"
  if grep -q "not found" <<<"$ldd_output"; then
    check_fail "shared-libraries: missing shared library for ${binary}: $(grep 'not found' <<<"$ldd_output")"
  fi
done
echo "ok - shared-libraries"

if ! service expressvpn-service start >/tmp/smoke-service-start.log 2>&1; then
  check_fail "service-start: $(cat /tmp/smoke-service-start.log)"
fi

service_ok=0
status_output=""
for attempt in $(seq 1 15); do
  status_output="$(service expressvpn-service status 2>&1 || true)"
  if grep -qi "is running" <<<"$status_output"; then
    service_ok=1
    break
  fi
  sleep 1
done
[[ "$service_ok" -eq 1 ]] || check_fail "service-start: service did not report running: ${status_output:-no output}"
echo "ok - service-start: ${status_output}"

echo "all smoke checks passed for ${SMOKE_PLATFORM}"
EOF
)

echo "Running smoke test for ${image} on ${platform}"
if ! docker run --rm --platform "$platform" \
  --env SMOKE_PLATFORM="$platform" \
  --env SMOKE_EXPECTED_UNAME="$expected_uname" \
  --env SMOKE_EXPECTED_MACHINE="$expected_machine" \
  --env SMOKE_VERSION_PATTERN="$version_pattern" \
  --entrypoint /bin/bash "$image" -c "$check_script"; then
  echo "FAIL: docker-run: smoke test container failed for ${platform}" >&2
  exit 1
fi
