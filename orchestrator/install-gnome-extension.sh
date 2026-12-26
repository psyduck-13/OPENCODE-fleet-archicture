#!/usr/bin/env bash
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/gnome-extension" && pwd)"
EXT_ID="fleet-control@opencode-fleet"
DEST_DIR="${HOME}/.local/share/gnome-shell/extensions/${EXT_ID}"

mkdir -p "${DEST_DIR}"
cp "${SRC_DIR}/metadata.json" "${SRC_DIR}/extension.js" "${SRC_DIR}/stylesheet.css" "${DEST_DIR}/"

echo "Installed GNOME Shell extension to ${DEST_DIR}"
if command -v gnome-extensions >/dev/null 2>&1; then
  gnome-extensions enable "${EXT_ID}" 2>/dev/null || echo "Note: log out and back in once so GNOME Shell discovers ${EXT_ID}, then run: gnome-extensions enable ${EXT_ID}"
fi
echo ""
echo "After logging back in, start the backend without the floating pill using:"
echo "  fleet-ui --stop && fleet-ui --no-pill"
