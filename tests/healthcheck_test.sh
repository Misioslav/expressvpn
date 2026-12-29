#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

mkdir -p "$tmp/bin" "$tmp/flag" "$tmp/logs"

# Stage healthcheck.sh with an isolated failure-flag path so tests never touch /tmp/expressvpn.
python3 - "$repo_root/files/healthcheck.sh" "$tmp/healthcheck.sh" "$tmp/flag/reconnect-failure.flag" <<'PY'
import pathlib, sys

src = pathlib.Path(sys.argv[1]).read_text()
dst = pathlib.Path(sys.argv[2])
flag_path = sys.argv[3]
dst.write_text(src.replace("/tmp/expressvpn/reconnect-failure.flag", flag_path))
dst.chmod(0o755)
PY

cat >"$tmp/bin/curl" <<'EOF'
#!/usr/bin/env bash
# Log each argument separated by '|' so exact header absence/presence can be asserted.
{
  printf 'CALL:'
  for arg in "$@"; do
    printf ' [%s]' "$arg"
  done
  printf '\n'
} >> "${FAKE_CURL_LOG:?}"

url="${@: -1}"
if [[ "$url" == "https://ipinfo.io" ]]; then
  if [[ "${FAKE_CURL_FAIL_IPINFO:-0}" == "1" ]]; then
    exit 22
  fi
  if [[ -n "${FAKE_IPINFO_JSON:-}" ]]; then
    printf '%s\n' "$FAKE_IPINFO_JSON"
  else
    printf '{"ip":"198.51.100.42"}\n'
  fi
  exit 0
fi

if [[ "$url" == https://hc-ping.com/* ]]; then
  if [[ "${FAKE_CURL_FAIL_HC:-0}" == "1" ]]; then
    exit 22
  fi
  printf 'OK\n'
  exit 0
fi

echo "unexpected curl url: $url" >&2
exit 99
EOF

cat >"$tmp/bin/getent" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_GETENT_LOG:?}"
if [[ "${1:-}" == "ahostsv4" ]]; then
  if [[ -n "${FAKE_GETENT_V4:-}" ]]; then
    printf '%s STREAM %s\n' "${FAKE_GETENT_V4}" "${2:-}"
    exit 0
  fi
  exit 2
fi
if [[ "${1:-}" == "hosts" ]]; then
  if [[ -n "${FAKE_GETENT_ANY:-}" ]]; then
    printf '%s %s\n' "${FAKE_GETENT_ANY}" "${2:-}"
    exit 0
  fi
  exit 2
fi
exit 2
EOF

cat >"$tmp/bin/expressvpnctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FAKE_CTL_LOG:?}"
exit 0
EOF

chmod +x "$tmp/bin/curl" "$tmp/bin/getent" "$tmp/bin/expressvpnctl"

export PATH="$tmp/bin:$PATH"
export FAKE_CURL_LOG="$tmp/logs/curl.log"
export FAKE_GETENT_LOG="$tmp/logs/getent.log"
export FAKE_CTL_LOG="$tmp/logs/ctl.log"
DESIRED_STATE_FILE="$tmp/flag/desired-state.json"

pass_count=0
fail_count=0

reset_state() {
  : >"$FAKE_CURL_LOG"
  : >"$FAKE_GETENT_LOG"
  : >"$FAKE_CTL_LOG"
  rm -f "$tmp/flag/reconnect-failure.flag" "$DESIRED_STATE_FILE"
}

pass_case() {
  pass_count=$((pass_count + 1))
  printf 'ok - %s\n' "$1"
}

fail_case() {
  fail_count=$((fail_count + 1))
  printf 'not ok - %s\n' "$1"
  if [[ -n "${2:-}" ]]; then
    printf '  detail: %s\n' "$2"
  fi
  printf '  --- curl log ---\n'
  sed 's/^/  /' "$FAKE_CURL_LOG" || true
  printf '  --- getent log ---\n'
  sed 's/^/  /' "$FAKE_GETENT_LOG" || true
  printf '  --- ctl log ---\n'
  sed 's/^/  /' "$FAKE_CTL_LOG" || true
}

run_hc() {
  set +e
  "$@" >"$tmp/out" 2>&1
  rc=$?
  set -e
}

# 1. BEARER unset omits Authorization header entirely.
reset_state
run_hc env -u DDNS -u BEARER IP="203.0.113.10" HEALTHCHECK="hc-unset" \
  FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 0 ]] \
  && grep -Fq '[https://ipinfo.io]' "$FAKE_CURL_LOG" \
  && grep -Fq '[https://hc-ping.com/hc-unset]' "$FAKE_CURL_LOG" \
  && ! grep -Fq 'Authorization' "$FAKE_CURL_LOG" \
  && ! grep -Fq '[-H]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '/fail' "$FAKE_CURL_LOG"; then
  pass_case "BEARER unset omits Authorization header and notifies healthy ping"
else
  fail_case "BEARER unset omits Authorization header" "rc=$rc"
fi

# 2. BEARER empty omits Authorization header entirely.
reset_state
run_hc env -u DDNS BEARER="" IP="203.0.113.10" HEALTHCHECK="hc-empty" \
  FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 0 ]] \
  && grep -Fq '[https://ipinfo.io]' "$FAKE_CURL_LOG" \
  && grep -Fq '[https://hc-ping.com/hc-empty]' "$FAKE_CURL_LOG" \
  && ! grep -Fq 'Authorization' "$FAKE_CURL_LOG" \
  && ! grep -Fq '[-H]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '/fail' "$FAKE_CURL_LOG"; then
  pass_case "BEARER empty omits Authorization header and notifies healthy ping"
else
  fail_case "BEARER empty omits Authorization header" "rc=$rc"
fi

# 3. BEARER set sends Authorization: Bearer <token> to ipinfo.io only and does not log token to output.
reset_state
run_hc env -u DDNS BEARER="fake-bearer-tok" IP="203.0.113.10" HEALTHCHECK="hc-set" \
  FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' bash "$tmp/healthcheck.sh"
ipinfo_line=$(grep -F '[https://ipinfo.io]' "$FAKE_CURL_LOG" || true)
hc_line=$(grep -F '[https://hc-ping.com/hc-set]' "$FAKE_CURL_LOG" || true)
if [[ "$rc" -eq 0 ]] \
  && grep -Fq '[Authorization: Bearer fake-bearer-tok]' <<<"$ipinfo_line" \
  && ! grep -Fq 'Authorization' <<<"$hc_line" \
  && ! grep -Fq 'fake-bearer-tok' "$tmp/out"; then
  pass_case "BEARER set sends Bearer header to ipinfo.io without leaking token to output or hc-ping"
else
  fail_case "BEARER set sends Bearer header" "rc=$rc"
fi

# 4. Neither DDNS nor IP (both unset) stays healthy without network or ctl calls.
reset_state
run_hc env -u DDNS -u IP HEALTHCHECK="hc-none" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 0 ]] && [[ ! -s "$FAKE_CURL_LOG" ]] && [[ ! -s "$FAKE_GETENT_LOG" ]] && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "neither DDNS nor IP exits 0 without external calls"
else
  fail_case "neither DDNS nor IP exits 0" "rc=$rc"
fi

# 5. DDNS unset and IP empty stays healthy without network or ctl calls.
reset_state
run_hc env -u DDNS IP="" HEALTHCHECK="hc-empty-ip" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 0 ]] && [[ ! -s "$FAKE_CURL_LOG" ]] && [[ ! -s "$FAKE_GETENT_LOG" ]] && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "DDNS unset and IP empty exits 0 without external calls"
else
  fail_case "DDNS unset and IP empty exits 0" "rc=$rc"
fi

# 6. DDNS empty notifies /fail and exits 1 (even if IP is also set).
reset_state
run_hc env DDNS="" IP="203.0.113.10" HEALTHCHECK="hc-empty-ddns" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 1 ]] \
  && grep -Fq '[https://hc-ping.com/hc-empty-ddns/fail]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '[https://ipinfo.io]' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "DDNS empty notifies /fail and exits 1 without querying ipinfo.io"
else
  fail_case "DDNS empty notifies /fail" "rc=$rc"
fi

# 7. DDNS unresolved by getent notifies /fail and exits 1.
reset_state
run_hc env -u IP DDNS="missing.example.invalid" HEALTHCHECK="hc-unres" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 1 ]] \
  && grep -Fxq 'ahostsv4 missing.example.invalid' "$FAKE_GETENT_LOG" \
  && grep -Fxq 'hosts missing.example.invalid' "$FAKE_GETENT_LOG" \
  && grep -Fq '[https://hc-ping.com/hc-unres/fail]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '[https://ipinfo.io]' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "unresolved DDNS falls back to getent hosts, notifies /fail, and exits 1"
else
  fail_case "unresolved DDNS notifies /fail" "rc=$rc"
fi

# 8. DDNS resolves via getent hosts fallback (e.g., IPv6) and differs from VPN IP -> healthy.
reset_state
run_hc env -u IP -u BEARER DDNS="v6.example.invalid" FAKE_GETENT_ANY="2001:db8::1" \
  FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' HEALTHCHECK="hc-v6" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 0 ]] \
  && grep -Fxq 'hosts v6.example.invalid' "$FAKE_GETENT_LOG" \
  && grep -Fq '[https://ipinfo.io]' "$FAKE_CURL_LOG" \
  && grep -Fq '[https://hc-ping.com/hc-v6]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '/fail' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "DDNS IPv6 fallback resolves and notifies healthy ping when VPN IP differs"
else
  fail_case "DDNS IPv6 fallback" "rc=$rc"
fi

# 9a. Both DDNS and IP set: DDNS takes precedence over IP (DDNS differs from VPN IP even when IP matches).
reset_state
run_hc env -u BEARER DDNS="home.example.invalid" FAKE_GETENT_V4="203.0.113.10" \
  IP="198.51.100.42" FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' HEALTHCHECK="hc-both-ok" \
  bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 0 ]] \
  && grep -Fxq 'ahostsv4 home.example.invalid' "$FAKE_GETENT_LOG" \
  && grep -Fq '[https://hc-ping.com/hc-both-ok]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '/fail' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "when both DDNS and IP are set, DDNS takes precedence (healthy path)"
else
  fail_case "both DDNS and IP set (healthy path)" "rc=$rc"
fi

# 9b. Both DDNS and IP set: DDNS matching VPN IP notifies /fail and exits 1 without mutating VPN or desired state.
reset_state
run_hc env -u BEARER DDNS="home.example.invalid" FAKE_GETENT_V4="198.51.100.42" \
  IP="203.0.113.10" FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' SERVER="de-fra" HEALTHCHECK="hc-both-leak" \
  DESIRED_STATE_FILE="$DESIRED_STATE_FILE" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 1 ]] \
  && grep -Fq '[https://hc-ping.com/hc-both-leak/fail]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '[https://hc-ping.com/hc-both-leak]' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]] \
  && [[ ! -e "$DESIRED_STATE_FILE" ]]; then
  pass_case "when both DDNS and IP are set, DDNS match notifies /fail and exits 1 without VPN or desired-state writes"
else
  fail_case "both DDNS and IP set (leak path)" "rc=$rc"
fi

# 10. Failure flag short-circuits immediately, notifies /fail, and exits 1.
reset_state
touch "$tmp/flag/reconnect-failure.flag"
run_hc env -u DDNS IP="203.0.113.10" HEALTHCHECK="hc-flag" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 1 ]] \
  && grep -Fq '[https://hc-ping.com/hc-flag/fail]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '[https://ipinfo.io]' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_GETENT_LOG" ]] \
  && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "reconnect-failure.flag notifies /fail and exits 1 without querying ipinfo.io"
else
  fail_case "reconnect-failure.flag" "rc=$rc"
fi

# 11. Public IP leak/match is report-only: notifies /fail and exits 1 without calling expressvpnctl or modifying desired state.
reset_state
expected_state='{"desired_connected":false,"target":"uk-lon","protocol":""}'
printf '%s\n' "$expected_state" >"$DESIRED_STATE_FILE"
run_hc env -u DDNS -u BEARER IP="198.51.100.42" FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' \
  SERVER="us-ny" HEALTHCHECK="hc-leak" DESIRED_STATE_FILE="$DESIRED_STATE_FILE" bash "$tmp/healthcheck.sh"
actual_state=$(cat "$DESIRED_STATE_FILE")
flag_entries=$(ls -A "$tmp/flag")
if [[ "$rc" -eq 1 ]] \
  && grep -Fq '[https://hc-ping.com/hc-leak/fail]' "$FAKE_CURL_LOG" \
  && ! grep -Fq '[https://hc-ping.com/hc-leak]' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]] \
  && [[ "$actual_state" == "$expected_state" ]] \
  && [[ "$flag_entries" == "desired-state.json" ]]; then
  pass_case "IP leak match notifies /fail and exits 1 without VPN mutation or desired-state writes"
else
  fail_case "IP leak match (report-only)" "rc=$rc state=$actual_state entries=$flag_entries"
fi

# 12a. ipinfo.io curl failure notifies /fail and exits 1 without reconnect.
reset_state
run_hc env -u DDNS -u BEARER IP="203.0.113.10" FAKE_CURL_FAIL_IPINFO=1 \
  HEALTHCHECK="hc-curlfail" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 1 ]] \
  && grep -Fq '[https://hc-ping.com/hc-curlfail/fail]' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "ipinfo.io curl failure notifies /fail and exits 1"
else
  fail_case "ipinfo.io curl failure" "rc=$rc"
fi

# 12b. ipinfo.io null/missing .ip notifies /fail and exits 1 without reconnect.
reset_state
run_hc env -u DDNS -u BEARER IP="203.0.113.10" FAKE_IPINFO_JSON='{"ip":null}' \
  HEALTHCHECK="hc-nullip" bash "$tmp/healthcheck.sh"
if [[ "$rc" -eq 1 ]] \
  && grep -Fq '[https://hc-ping.com/hc-nullip/fail]' "$FAKE_CURL_LOG" \
  && [[ ! -s "$FAKE_CTL_LOG" ]]; then
  pass_case "ipinfo.io null IP notifies /fail and exits 1"
else
  fail_case "ipinfo.io null IP" "rc=$rc"
fi

# 13. HEALTHCHECK unset skips hc-ping.com calls on both healthy and failure paths.
reset_state
run_hc env -u DDNS -u BEARER -u HEALTHCHECK IP="203.0.113.10" \
  FAKE_IPINFO_JSON='{"ip":"198.51.100.42"}' bash "$tmp/healthcheck.sh"
rc_ok=$rc
no_hc_ok=0
grep -Fq 'hc-ping.com' "$FAKE_CURL_LOG" && no_hc_ok=1 || true

reset_state
touch "$tmp/flag/reconnect-failure.flag"
run_hc env -u DDNS -u HEALTHCHECK IP="203.0.113.10" bash "$tmp/healthcheck.sh"
rc_fail=$rc
if [[ "$rc_ok" -eq 0 && "$no_hc_ok" -eq 0 && "$rc_fail" -eq 1 ]] && [[ ! -s "$FAKE_CURL_LOG" ]]; then
  pass_case "unset HEALTHCHECK skips hc-ping.com calls on both healthy and failure paths"
else
  fail_case "unset HEALTHCHECK" "rc_ok=$rc_ok rc_fail=$rc_fail"
fi

printf '\nSummary: %d passed, %d failed\n' "$pass_count" "$fail_count"
if [[ "$fail_count" -ne 0 ]]; then
  exit 1
fi
