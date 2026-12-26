#!/usr/bin/env bash
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/gnome-extension" && pwd)"
EXT_ID="fleet-control@opencode-fleet"
DEST_DIR="${HOME}/.local/share/gnome-shell/extensions/${EXT_ID}"

mkdir -p "${DEST_DIR}"
cp "${SRC_DIR}/metadata.json" "${SRC_DIR}/extension.js" "${SRC_DIR}/stylesheet.css" "${DEST_DIR}/"

echo "Installed GNOME Shell extension to ${DEST_DIR}"

if command -v gnome-extensions >/dev/null 2>&1; then
  # 1. Try direct enable (works immediately if GNOME Shell already sees the extension)
  if ! gnome-extensions enable "${EXT_ID}" 2>/dev/null; then
    # 2. Try D-Bus reload/enable without logging out (safe for RDP sessions!)
    if command -v gdbus >/dev/null 2>&1; then
      gdbus call --session --dest org.gnome.Shell \
        --object-path /org/gnome/Shell \
        --method org.gnome.Shell.Extensions.EnableExtension "${EXT_ID}" >/dev/null 2>&1 || true
    fi
    # 3. On X11 only (e.g. xrdp), trigger in-place Shell reload (keeps session & apps alive)
    if [[ "${XDG_SESSION_TYPE:-}" == "x11" ]] && command -v gdbus >/dev/null 2>&1; then
      gdbus call --session --dest org.gnome.Shell \
        --object-path /org/gnome/Shell \
        --method org.gnome.Shell.Eval "global.reexec_self()" >/dev/null 2>&1 || true
    fi
    sleep 1
    gnome-extensions enable "${EXT_ID}" 2>/dev/null || true
  fi

  if gnome-extensions info "${EXT_ID}" 2>/dev/null | grep -q "State: ACTIVE"; then
    echo "  [OK] Top-bar button ● Fleet-Control is ACTIVE right now (no logout needed)."
    echo "  Launch backend without floating pill: fleet-ui --no-pill (or node-setup --no-pill)"
    exit 0
  fi
fi

echo "  [NOTE] GNOME Wayland has not loaded the brand-new extension yet (no logout forced — safe for RDP)."
echo "         Use the floating pill right now (fleet-ui / node-setup), and the top-bar button will"
echo "         activate automatically on the next natural reboot."
