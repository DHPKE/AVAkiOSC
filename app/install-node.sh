#!/usr/bin/env bash
# install-node.sh - install the official Node.js LTS build (node + npm + npx) for AVAkiOSC apps.
#
# Used by setup-avakiosc.sh at install time and by the WebAdmin ("Install Node.js runtime").
# Runs as root or as the kiosk user; it only needs write access to the parent of NODE_PREFIX.
#
# Environment:
#   NODE_PREFIX  install location (default: /opt/avakiosc/node)
#   NODE_MAJOR   Node.js major version (default: 24, or 22 on 32-bit ARM, which Node 24 no longer ships)
set -euo pipefail

PREFIX="${NODE_PREFIX:-/opt/avakiosc/node}"

case "$(uname -m)" in
  x86_64|amd64)  ARCH=x64;    DEFAULT_MAJOR=24 ;;
  aarch64|arm64) ARCH=arm64;  DEFAULT_MAJOR=24 ;;
  armv7l|armv7*) ARCH=armv7l; DEFAULT_MAJOR=22 ;;
  *) echo "Unsupported CPU architecture: $(uname -m)" >&2; exit 1 ;;
esac
MAJOR="${NODE_MAJOR:-$DEFAULT_MAJOR}"
BASE_URL="https://nodejs.org/dist/latest-v${MAJOR}.x"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

echo "Looking up the latest Node.js ${MAJOR}.x for linux-${ARCH}..."
curl -fsSL --retry 3 "${BASE_URL}/SHASUMS256.txt" -o "$WORK/SHASUMS256.txt"
LINE="$(grep -E "  node-v[0-9.]+-linux-${ARCH}\.tar\.gz$" "$WORK/SHASUMS256.txt" | head -n1 || true)"
if [ -z "$LINE" ]; then
  echo "No official Node.js ${MAJOR}.x build for linux-${ARCH}." >&2
  exit 1
fi
FILE="${LINE##* }"

echo "Downloading ${FILE}..."
curl -fsSL --retry 3 "${BASE_URL}/${FILE}" -o "$WORK/${FILE}"
(cd "$WORK" && echo "$LINE" | sha256sum -c -)

echo "Unpacking to ${PREFIX}..."
mkdir -p "$(dirname "$PREFIX")"
rm -rf "${PREFIX}.new" "${PREFIX}.old"
mkdir -p "${PREFIX}.new"
tar -xzf "$WORK/${FILE}" -C "${PREFIX}.new" --strip-components=1 --no-same-owner
if [ -d "$PREFIX" ]; then
  mv "$PREFIX" "${PREFIX}.old"
fi
mv "${PREFIX}.new" "$PREFIX"
rm -rf "${PREFIX}.old"

export PATH="${PREFIX}/bin:${PATH}"
# yarn and pnpm shims next to node, so package.json scripts that call them work
# (corepack fetches the version a project asks for on first use)
if [ -x "${PREFIX}/bin/corepack" ]; then
  corepack enable --install-directory "${PREFIX}/bin" || echo "WARNING: corepack enable failed (yarn/pnpm shims missing)"
fi
echo "Installed node $(node --version), npm $(npm --version) in ${PREFIX}"
