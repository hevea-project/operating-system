#!/bin/bash
# bump-homeassistant.sh - Cut a new Hevea OS version when Home Assistant ships a new release
#
# What it does:
#   1. Resolve the target Core version (--version, else upstream
#      https://version.home-assistant.io/stable.json .homeassistant) and the
#      upstream Supervisor version.
#   2. Update the offline fallback buildroot-external/package/hassio/version.json
#      (core version for all boards + supervisor). NOTE: this file is only used
#      when the update server is unreachable at build time; the version actually
#      served to devices is the one in the published stable.json — that is why
#      step 4 passes --core-version to release.sh explicitly.
#   3. Build and push the patched Core image (and Supervisor image if its
#      version changed) so ghcr.io/hevea-project/<machine>-homeassistant:<ver>
#      exists before any device is told to pull it.
#   4. Optionally run release.sh --core-version <ver> ... to build the OS and
#      publish the new stable.json.
#
# Usage:
#   ./scripts/bump-homeassistant.sh [options]
#
# Options:
#   --version <ver>            Target HA Core version (default: upstream stable)
#   --supervisor-version <v>   Target Supervisor version (default: upstream stable)
#   --boards <list>            Boards for the release (default: rpi4_64,ova)
#   --no-images                Skip building/pushing patched images (assume published)
#   --no-release               Stop after the image build; print the release.sh command
#   --dry-run                  Print what would be done without executing
#   -h, --help                 Show this help
#
# Examples:
#   ./scripts/bump-homeassistant.sh                          # bump to upstream stable, build images, release rpi4_64,ova
#   ./scripts/bump-homeassistant.sh --version 2026.12.1 --no-release
#   ./scripts/bump-homeassistant.sh --dry-run

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HAOS_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VERSION_JSON="${HAOS_ROOT}/buildroot-external/package/hassio/version.json"

CORE_VERSION=""
SUPERVISOR_VERSION=""
BOARDS="rpi4_64,ova"
BUILD_IMAGES=true
DO_RELEASE=true
DRY_RUN=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version) CORE_VERSION="$2"; shift 2 ;;
        --supervisor-version) SUPERVISOR_VERSION="$2"; shift 2 ;;
        --boards) BOARDS="$2"; shift 2 ;;
        --no-images) BUILD_IMAGES=false; shift ;;
        --no-release) DO_RELEASE=false; shift ;;
        --dry-run) DRY_RUN=true; shift ;;
        -h|--help)
            sed -n '2,30p' "$0"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 1
            ;;
    esac
done

run() {
    if [ "$DRY_RUN" = true ]; then
        echo "[DRY-RUN] $*"
    else
        echo "+ $*"
        "$@"
    fi
}

# --- 1. Resolve target versions ---------------------------------------------
UPSTREAM_JSON="$(curl -sf https://version.home-assistant.io/stable.json)"
UP_CORE="$(echo "$UPSTREAM_JSON" | jq -r '.homeassistant.default // .homeassistant')"
UP_SUPERVISOR="$(echo "$UPSTREAM_JSON" | jq -r '.supervisor')"
[ -z "$CORE_VERSION" ] && CORE_VERSION="$UP_CORE"
[ -z "$SUPERVISOR_VERSION" ] && SUPERVISOR_VERSION="$UP_SUPERVISOR"

CURRENT_CORE="$(jq -r '.homeassistant.default' "$VERSION_JSON")"
CURRENT_SUPERVISOR="$(jq -r '.supervisor' "$VERSION_JSON")"

echo "Current (fallback version.json): core=${CURRENT_CORE} supervisor=${CURRENT_SUPERVISOR}"
echo "Upstream stable:                 core=${UP_CORE} supervisor=${UP_SUPERVISOR}"
echo "Target:                          core=${CORE_VERSION} supervisor=${SUPERVISOR_VERSION}"

if [ "$CORE_VERSION" = "$CURRENT_CORE" ] && [ "$SUPERVISOR_VERSION" = "$CURRENT_SUPERVISOR" ]; then
    echo "Already up to date."
fi

# --- 2. Update the offline fallback version.json ----------------------------
if [ "$CORE_VERSION" != "$CURRENT_CORE" ] || [ "$SUPERVISOR_VERSION" != "$CURRENT_SUPERVISOR" ]; then
    if [ "$DRY_RUN" = true ]; then
        echo "[DRY-RUN] jq update of ${VERSION_JSON}: core->${CORE_VERSION} supervisor->${SUPERVISOR_VERSION}"
    else
        jq --arg core "$CORE_VERSION" --arg sup "$SUPERVISOR_VERSION" \
           '.supervisor = $sup | .homeassistant = (.homeassistant | with_entries(.value = $core))' \
           "$VERSION_JSON" > "${VERSION_JSON}.tmp" && mv "${VERSION_JSON}.tmp" "$VERSION_JSON"
        echo "Updated fallback ${VERSION_JSON}: core=${CORE_VERSION} supervisor=${SUPERVISOR_VERSION}"
    fi
fi

# --- 3. Build and push the patched images -----------------------------------
if [ "$BUILD_IMAGES" = true ]; then
    run "${SCRIPT_DIR}/build-homeassistant-image.sh" --version "$CORE_VERSION"
    if [ "$SUPERVISOR_VERSION" != "$CURRENT_SUPERVISOR" ]; then
        run "${SCRIPT_DIR}/build-supervisor-image.sh" --version "$SUPERVISOR_VERSION"
    fi
else
    echo "Skipping image builds (assume ghcr.io/hevea-project images already published for core=${CORE_VERSION})"
fi

# --- 4. Release (build OS + publish stable.json with the new core version) ---
RELEASE_CMD="${SCRIPT_DIR}/release.sh --boards '${BOARDS}' --core-version '${CORE_VERSION}'"
if [ "$SUPERVISOR_VERSION" != "$CURRENT_SUPERVISOR" ]; then
    echo "NOTE: supervisor version changed too — the supervisor image was rebuilt;"
    echo "      version.json fallback now carries supervisor=${SUPERVISOR_VERSION}."
fi
if [ "$DO_RELEASE" = true ]; then
    run bash -c "$RELEASE_CMD"
else
    echo ""
    echo "Images ready. To build the OS and publish the manifest with core=${CORE_VERSION}, run:"
    echo "  $RELEASE_CMD"
fi
