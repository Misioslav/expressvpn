#!/bin/bash
set -euo pipefail

# ExpressVPN Docker Build Script
# Builds ExpressVPN image for Debian trixie-slim on linux/amd64 and linux/arm64
# Keeps linux/amd64 as the default push target; linux/arm64 uses its own tags
# Supports the 64-bit ARM target only; 32-bit ARM is not supported upstream.

usage() {
  echo "Usage: $0 <version> <repository> [tag] [action] [platforms]"
  echo "Defaults: tag=latest, action=load, platforms=host architecture for load, linux/amd64 for push"
  echo "Action: 'load' (local single platform) or 'push' (registry)"
  echo "Platforms: comma-separated linux/amd64 and/or linux/arm64 (or PLATFORMS env)"
  echo "Tags: linux/amd64 uses latest/<version>; linux/arm64 uses separate -arm64 tags; multi-platform push is opt-in"
  echo "Cleanup: CLEANUP=none (default), 'image' (remove just-loaded image), 'cache' (prune buildx cache), or 'all'"
  exit 1
}

trim() {
  printf '%s' "$1" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'
}

builder_guidance() {
  echo "Configure a multi-platform builder with QEMU/binfmt (for example docker-container driver) or a native ARM64 builder, then retry." >&2
}

host_platform() {
  local machine
  machine="$(uname -m)"
  case "$machine" in
    x86_64|amd64) printf 'linux/amd64\n' ;;
    aarch64|arm64) printf 'linux/arm64\n' ;;
    *)
      echo "Unsupported host architecture '${machine}'. Supported platforms: linux/amd64, linux/arm64." >&2
      exit 1
      ;;
  esac
}

normalize_platforms() {
  local raw="$1" platform normalized=""
  local -a requested_platforms
  IFS=',' read -r -a requested_platforms <<<"$raw"
  for platform in "${requested_platforms[@]}"; do
    platform="$(trim "$platform")"
    case "$platform" in
      linux/amd64|linux/arm64) ;;
      *)
        echo "Unsupported platform '${platform}'. Supported platforms: linux/amd64, linux/arm64." >&2
        exit 1
        ;;
    esac
    if [[ -z "$normalized" ]]; then
      normalized="$platform"
    else
      normalized="${normalized},${platform}"
    fi
  done
  printf '%s\n' "$normalized"
}

builder_platforms() {
  local output platforms
  if ! output="$(docker buildx inspect --bootstrap 2>/dev/null)"; then
    echo "Unable to inspect the active buildx builder." >&2
    builder_guidance
    return 1
  fi
  platforms="$(printf '%s\n' "$output" | sed -n 's/^[[:space:]]*Platforms:[[:space:]]*//p' | tr '\n' ',' | sed 's/,$//')"
  if [[ -z "$platforms" ]]; then
    echo "Unable to determine the active buildx builder platforms." >&2
    builder_guidance
    return 1
  fi
  printf '%s\n' "$platforms"
}

check_builder_support() {
  local requested_csv="$1" supported_csv entry requested_platform
  local -a entries requested_platforms
  supported_csv="$(builder_platforms)" || return 1

  IFS=',' read -r -a requested_platforms <<<"$requested_csv"
  for requested_platform in "${requested_platforms[@]}"; do
    local found=0
    IFS=',' read -r -a entries <<<"$supported_csv"
    for entry in "${entries[@]}"; do
      entry="$(trim "$entry")"
      if [[ "$entry" == "$requested_platform" || "$entry" == "$requested_platform"/* ]]; then
        found=1
        break
      fi
    done
    if [[ "$found" -ne 1 ]]; then
      echo "Requested platform '${requested_platform}' is not supported by the active buildx builder." >&2
      builder_guidance
      return 1
    fi
  done
}

build_image() {
  local version="$1" repository="$2" tag="$3" action="$4" platforms="$5"
  local image_name="${repository}/expressvpn:${tag}"

  echo "Building ${tag} (trixie-slim on ${platforms}) - ${action}"

  local build_args=(
    --build-arg EXPRESSVPN_VERSION="$version"
    --build-arg DISTRIBUTION="trixie-slim"
    --platform "$platforms"
    -t "$image_name"
  )

  if [[ "$action" == "push" ]]; then
    build_args+=(--push)
  else
    build_args+=(--load)
  fi

  docker buildx build "${build_args[@]}" .
}

validate_cleanup() {
  case "$1" in
    none|image|cache|all) ;;
    *)
      echo "Unsupported CLEANUP '${1}'. Use 'none', 'image', 'cache', or 'all'." >&2
      exit 1
      ;;
  esac
}

cleanup_build() {
  local cleanup="$1" action="$2" image_name="$3"
  case "$cleanup" in
    none) ;;
    image)
      if [[ "$action" == "load" ]]; then
        docker image rm "$image_name"
      fi
      ;;
    cache)
      docker buildx prune -f
      ;;
    all)
      if [[ "$action" == "load" ]]; then
        docker image rm "$image_name"
      fi
      docker buildx prune -f
      ;;
  esac
}

main() {
  [[ $# -lt 2 ]] && usage

  local version="$1" repository="$2" tag="${3:-latest}" action="${4:-load}"
  local raw_platforms="${5:-${PLATFORMS:-}}"
  local cleanup="${CLEANUP:-none}"

  case "$action" in
    load|push) ;;
    *)
      echo "Unsupported action '${action}'. Use 'load' or 'push'." >&2
      exit 1
      ;;
  esac

  validate_cleanup "$cleanup"

  if [[ -z "$raw_platforms" ]]; then
    if [[ "$action" == "push" ]]; then
      # Preserve existing latest/version tags as linux/amd64; ARM64 pushes use
      # explicit PLATFORMS=linux/arm64 with separate -arm64 tags.
      raw_platforms="linux/amd64"
    else
      raw_platforms="$(host_platform)"
    fi
  fi

  local platforms
  platforms="$(normalize_platforms "$raw_platforms")"

  if [[ "$action" == "load" && "$platforms" == *,* ]]; then
    echo "Multiple platforms are not supported with 'load'. Use a single platform or action 'push'." >&2
    exit 1
  fi

  check_builder_support "$platforms"

  build_image "$version" "$repository" "$tag" "$action" "$platforms"

  cleanup_build "$cleanup" "$action" "${repository}/expressvpn:${tag}"
}

main "$@"
