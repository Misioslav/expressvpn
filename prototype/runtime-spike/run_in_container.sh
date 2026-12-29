#!/bin/bash
set -euo pipefail

# Non-production helper to run the Python 3 runtime spike prototype inside a
# container without an ExpressVPN account, credentials, TUN device, or network.
#
# Usage:
#   bash prototype/runtime-spike/run_in_container.sh [image] [platform]
#
# Examples:
#   bash prototype/runtime-spike/run_in_container.sh misioslav/expressvpn:latest-arm64 linux/arm64
#   bash prototype/runtime-spike/run_in_container.sh python:3.13-slim-trixie linux/amd64

IMAGE="${1:-misioslav/expressvpn:latest-arm64}"
PLATFORM="${2:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

docker_args=(run --rm --network none --read-only --tmpfs /tmp:rw,exec,size=32m -v "${SCRIPT_DIR}/runtime_spike.py:/spike/runtime_spike.py:ro" --entrypoint python3)
if [[ -n "$PLATFORM" ]]; then
  docker_args+=(--platform "$PLATFORM")
fi
docker_args+=("$IMAGE" /spike/runtime_spike.py --check all)

exec docker "${docker_args[@]}"
