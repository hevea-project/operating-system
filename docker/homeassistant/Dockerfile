# Patched Home Assistant Core image for Hevea OS.
#
# Only the default Thread network name prefix is changed: HA core generates
# "ha-thread-<panid>" (homeassistant/components/otbr/util.py,
# compose_default_network_name); Hevea OS forms "hevea-thread-<panid>".
# This only affects networks formed after this image is deployed: the name
# is stored in the OTBR dataset and feeds the PSKc derivation
# (compute_pskc(ext_pan_id, network_name, passphrase)), so renaming an
# existing network would drop its nodes. Everything else is the stock
# upstream image, byte for byte.
#
# Build and push one image per machine, tagged with the upstream Core
# version (this is the tag version.json "images.core" points to):
#
#   docker buildx build --platform linux/arm64 \
#       --build-arg MACHINE=raspberrypi4-64 --build-arg VERSION=2026.9.3 \
#       -t ghcr.io/hevea-project/raspberrypi4-64-homeassistant:2026.9.3 \
#       --push docker/homeassistant
#
# or simply: scripts/build-homeassistant-image.sh

ARG MACHINE=raspberrypi4-64
ARG VERSION
FROM ghcr.io/home-assistant/${MACHINE}-homeassistant:${VERSION}

RUN util_py="$(find /usr/src/homeassistant -path '*/components/otbr/util.py' -print | head -1)" \
    && test -n "${util_py}" \
    && sed -i 's|f"ha-thread-{pan_id:04x}"|f"hevea-thread-{pan_id:04x}"|' "${util_py}" \
    && grep -q 'return f"hevea-thread-{pan_id:04x}"' "${util_py}"
