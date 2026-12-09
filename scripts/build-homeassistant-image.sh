#!/bin/bash
# build-homeassistant-image.sh - Build and push the patched Hevea Home Assistant Core image
#
# Wraps the stock upstream Core image and patches only the default Thread
# network name prefix (see docker/homeassistant/Dockerfile) so Hevea sites
# form "hevea-thread-<panid>" networks instead of "ha-thread-<panid>".
# The image is published per machine under
# <registry>/<machine>-homeassistant:<version>, which is what version.json
# "images.core" points to.
#
# Usage:
#   ./scripts/build-homeassistant-image.sh [options]
#
# Options:
#   --version <ver>     Upstream Core version to wrap
#                       (default: .homeassistant.default from buildroot-external/package/hassio/version.json)
#   --machines <list>   Comma-separated machine list
#                       (default: raspberrypi4-64,qemux86-64)
#   --registry <reg>    Target registry prefix (default: ghcr.io/hevea-project)
#   --no-push           Build without pushing (local smoke test)
#   --dry-run           Print what would be done without executing
#   -h, --help          Show this help
#
# Authentication: run `docker login ghcr.io` beforehand, or export
# GITHUB_TOKEN (and optionally GITHUB_USER, default: hevea-project).
#
# Example:
#   ./scripts/build-homeassistant-image.sh                  # wrap current version, both machines, push
#   ./scripts/build-homeassistant-image.sh --version 2026.9.3 --no-push

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HAOS_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

VERSION=""
MACHINES="raspberrypi4-64,qemux86-64"
REGISTRY="ghcr.io/hevea-project"
PUSH=true
DRY_RUN=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) VERSION="$2"; shift 2 ;;
        --machines) MACHINES="$2"; shift 2 ;;
        --registry) REGISTRY="$2"; shift 2 ;;
        --no-push) PUSH=false; shift ;;
        --dry-run) DRY_RUN=true; shift ;;
        -h|--help)
            sed -n '2,27p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

if [ -z "$VERSION" ]; then
    VERSION="$(jq -r '.homeassistant.default' "${HAOS_ROOT}/buildroot-external/package/hassio/version.json")"
fi

machine_platform() {
    case "$1" in
        qemux86-64|generic-x86-64) echo "linux/amd64" ;;
        odroid-c2)                 echo "linux/arm/v7" ;;
        *)                         echo "linux/arm64" ;;
    esac
}

echo "Core version: ${VERSION}"
echo "Registry:     ${REGISTRY}"
echo "Machines:     ${MACHINES}"
echo "Push:         ${PUSH}"

# ---------------------------------------------------------------------------
# Pick a buildx builder that can actually run the RUN steps of non-native
# platforms (see build-supervisor-image.sh).
# ---------------------------------------------------------------------------
BUILDER="default"
case "$(uname -m)" in
    x86_64)  native_platform="linux/amd64" ;;
    aarch64) native_platform="linux/arm64" ;;
    *)       native_platform="linux/$(uname -m)" ;;
esac
need_container_builder=false
IFS=',' read -ra MACHINE_ARRAY <<< "$MACHINES"
for machine in "${MACHINE_ARRAY[@]}"; do
    platform="$(machine_platform "$machine")"
    if [ "$platform" != "$native_platform" ] \
       && ! docker buildx inspect "$BUILDER" --bootstrap 2>/dev/null | grep -q "$platform"; then
        need_container_builder=true
    fi
done
if [ "$need_container_builder" = true ]; then
    if docker buildx inspect hevea-homeassistant >/dev/null 2>&1; then
        BUILDER="hevea-homeassistant"
    else
        docker buildx create --name hevea-homeassistant --driver docker-container
        docker buildx inspect hevea-homeassistant --bootstrap
        BUILDER="hevea-homeassistant"
    fi
    echo "Using buildx builder '${BUILDER}' (docker-container driver, provides qemu emulation)"
fi

if [ "$DRY_RUN" = false ] && [ "$PUSH" = true ]; then
    if [ -n "${GITHUB_TOKEN:-}" ]; then
        echo "${GITHUB_TOKEN}" | docker login ghcr.io -u "${GITHUB_USER:-hevea-project}" --password-stdin
    fi
fi

for machine in "${MACHINE_ARRAY[@]}"; do
    platform="$(machine_platform "$machine")"

    image="${REGISTRY}/${machine}-homeassistant"
    cmd="docker buildx build --builder '${BUILDER}' --platform '${platform}' \
        --build-arg MACHINE='${machine}' --build-arg VERSION='${VERSION}' \
        --file '${HAOS_ROOT}/docker/homeassistant/Dockerfile' \
        --tag '${image}:${VERSION}' --tag '${image}:latest' \
        $([ "$PUSH" = true ] && echo '--push' || echo '--load') \
        '${HAOS_ROOT}/docker/homeassistant'"

    if [ "$DRY_RUN" = true ]; then
        echo "[DRY-RUN] ${cmd}"
    else
        echo "=== Building ${image}:${VERSION} (${platform}) ==="
        eval "$cmd"
    fi
done

if [ "$DRY_RUN" = false ]; then
    echo "Done. Pushed tags per machine: ${VERSION}, latest"
fi
