#!/usr/bin/env bash
# ==============================================================================
# uninstall.sh — Cleanly uninstall OpenCode Fleet v2 services & launchers
#
# Usage:
#   ./uninstall.sh            # Stop & remove user services and launchers (keeps Ollama & models)
#   ./uninstall.sh --purge    # Also remove ~/.config/fleet-v2 (token/state) and .venv-fleet
#   ./uninstall.sh --system   # Also remove root-owned sudoers & Ollama drop-in (prompts sudo)
#   ./uninstall.sh --all      # Equivalent to --purge --system
# ==============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
PURGE=0
SYSTEM=0

for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    --system) SYSTEM=1 ;;
    --all) PURGE=1; SYSTEM=1 ;;
    -h|--help)
      sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "Unknown flag: $arg" >&2; exit 1 ;;
  esac
done

echo "[1/4] Stopping & disabling Fleet v2 systemd user services..."
if command -v systemctl >/dev/null 2>&1; then
  for svc in fleet-node-widget.service fleet-node-agent.service fleet-orchestrator-widget.service; do
    systemctl --user stop "$svc" 2>/dev/null || true
    systemctl --user disable "$svc" 2>/dev/null || true
    rm -f "${SYSTEMD_DIR}/${svc}"
  done
  systemctl --user daemon-reload 2>/dev/null || true
  systemctl --user reset-failed 2>/dev/null || true
fi

echo "[2/4] Removing launcher scripts..."
rm -f "${HOME}/.local/bin/fleet-ui" "${HOME}/.local/bin/fleet-node-ui" "${HOME}/.local/bin/node-setup"

if [[ "$PURGE" -eq 1 ]]; then
  echo "[3/4] Purging local state (~/.config/fleet-v2) and .venv-fleet..."
  rm -rf "${HOME}/.config/fleet-v2" "${DIR}/.venv-fleet"
else
  echo "[3/4] Keeping ~/.config/fleet-v2 and .venv-fleet (pass --purge to delete them)."
fi

if [[ "$SYSTEM" -eq 1 ]]; then
  echo "[4/4] Removing root-owned sudoers & Ollama drop-in..."
  sudo rm -f /etc/sudoers.d/fleet-v2-ollama /etc/systemd/system/ollama.service.d/90-fleet-v2.conf /etc/systemd/system/ollama.service.d/zz-99-fleet-v2.conf
  sudo systemctl daemon-reload 2>/dev/null || true
else
  echo "[4/4] Keeping system Ollama drop-in & sudoers (pass --system to remove them)."
fi

echo ""
echo "OpenCode Fleet v2 uninstalled. (Ollama and downloaded models were NOT removed.)"
