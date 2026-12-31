#!/usr/bin/env bash
# ==============================================================================
# install.sh — Self-healing unified installer for OpenCode Fleet v2
#
# Checks if Fleet v2 is already installed, verifies whether it matches the
# current codebase fingerprint (SHA-256), and lets the user choose:
#   1) Update         (update services/configs/launchers, keep token & models)
#   2) Reinstall      (clean repair + full setup)
#   3) Quit untouched (make zero changes)
#
# Usage:
#   ./install.sh                  # Interactive prompt
#   ./install.sh --node           # Install/update Worker Node setup (forwards extra flags)
#   ./install.sh --orchestrator   # Install/update Main Orchestrator setup
#   ./install.sh --both           # Install/update both on the same machine (e.g. ASUS)
# ==============================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${HOME}/.config/fleet-v2"
STAMP_FILE="${STATE_DIR}/install.sha256"
SYSTEMD_DIR="${HOME}/.config/systemd/user"

chmod +x "${DIR}/node/setup-node.sh" "${DIR}/node/node_agent.py" "${DIR}/node/node_widget.py" "${DIR}/node/fleet_node_cli.py" \
         "${DIR}/orchestrator/setup-orchestrator.sh" "${DIR}/orchestrator/orchestrator_widget.py" \
         "${DIR}/mcp_server/server.py" "${DIR}/uninstall.sh" "${DIR}/pair-key.sh" "${DIR}/sync-ollama-models.sh"

compute_fingerprint() {
  python3 - "$DIR" <<'PYEOF'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
h = hashlib.sha256()
skip_dirs = {".venv-fleet", "__pycache__", ".git", ".fleet"}
for p in sorted(root.rglob("*")):
    rel = p.relative_to(root)
    if any(part in skip_dirs for part in rel.parts):
        continue
    if p.is_file() and p.suffix in (".py", ".sh", ".md", ".json", ".js", ".css", ".ps1"):
        if p.name in ("fleet.json", "masters.json", "opencode.json"):
            continue
        h.update(str(rel).encode("utf-8"))
        h.update(p.read_bytes())
print(h.hexdigest())
PYEOF
}

detect_existing_install() {
  local found=0
  [[ -f "/etc/systemd/system/fleet-node-agent.service" ]] && found=1
  [[ -f "${SYSTEMD_DIR}/fleet-node-agent.service" ]] && found=1
  [[ -f "${SYSTEMD_DIR}/fleet-orchestrator-widget.service" ]] && found=1
  [[ -x "${HOME}/.local/bin/node-setup" ]] && found=1
  [[ -x "${HOME}/.local/bin/fleet-node" ]] && found=1
  [[ -x "${HOME}/.local/bin/fleet-ui" ]] && found=1
  return $((found == 0))
}

detect_saved_mode() {
  if [[ -f "/etc/systemd/system/fleet-node-agent.service" ]]; then
    echo "--node-server"
    return
  fi
  local has_node=0 has_orch=0
  [[ -f "${SYSTEMD_DIR}/fleet-node-agent.service" || -x "${HOME}/.local/bin/node-setup" ]] && has_node=1
  [[ -f "${SYSTEMD_DIR}/fleet-orchestrator-widget.service" || -x "${HOME}/.local/bin/fleet-ui" ]] && has_orch=1
  if [[ "$has_node" -eq 1 && "$has_orch" -eq 1 ]]; then
    echo "--both"
  elif [[ "$has_orch" -eq 1 ]]; then
    echo "--orchestrator"
  else
    echo "--node"
  fi
}

load_saved_node_args() {
  SAVED_NODE_ARGS=()
  local svc="${SYSTEMD_DIR}/fleet-node-agent.service"
  [[ -f "/etc/systemd/system/fleet-node-agent.service" ]] && svc="/etc/systemd/system/fleet-node-agent.service"
  [[ -f "$svc" ]] || return 0
  local parsed
  parsed="$(python3 - "$svc" <<'PYEOF'
import shlex, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
exec_line = ""
for line in text.splitlines():
    if line.strip().startswith("ExecStart="):
        exec_line = line.strip().split("=", 1)[1].strip()
        break
if not exec_line:
    sys.exit(0)
toks = shlex.split(exec_line)
mapping = {"--node-id": "--node-id", "--node-name": "--name", "--bind": "--ip"}
out = []
i = 0
while i < len(toks) - 1:
    if toks[i] in mapping:
        out.extend([mapping[toks[i]], toks[i + 1]])
        i += 2
    else:
        i += 1
for item in out:
    print(item)
PYEOF
)"
  if [[ -n "$parsed" ]]; then
    while IFS= read -r line; do
      SAVED_NODE_ARGS+=("$line")
    done <<< "$parsed"
  fi
}

save_fingerprint() {
  mkdir -p "$STATE_DIR"
  compute_fingerprint > "$STAMP_FILE"
}

repair_if_broken() {
  local venv="${DIR}/.venv-fleet"
  if [[ -d "$venv" ]]; then
    if [[ ! -x "${venv}/bin/python" ]] || ! "${venv}/bin/python" -c "import sys" >/dev/null 2>&1; then
      echo "[repair] Detected corrupted .venv-fleet — recreating cleanly..."
      rm -rf "$venv"
    elif ! "${venv}/bin/python" -c "import PySide6" >/dev/null 2>&1; then
      echo "[repair] .venv-fleet is missing PySide6 — setup will install it cleanly."
    fi
  fi
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user reset-failed fleet-node-agent.service fleet-node-widget.service fleet-orchestrator-widget.service 2>/dev/null || true
  fi
}

CURRENT_FP="$(compute_fingerprint)"
ACTION="install"

if detect_existing_install; then
  INSTALLED_FP=""
  [[ -f "$STAMP_FILE" ]] && INSTALLED_FP="$(cat "$STAMP_FILE" 2>/dev/null || true)"
  echo "=========================================="
  echo "  Existing OpenCode Fleet v2 Detected"
  echo "=========================================="
  if [[ -n "$INSTALLED_FP" && "$INSTALLED_FP" == "$CURRENT_FP" ]]; then
    echo "  Status: UP TO DATE (matches this codebase)"
  elif [[ -n "$INSTALLED_FP" ]]; then
    echo "  Status: OUTDATED (differs from this codebase)"
  else
    echo "  Status: UNKNOWN VERSION (no fingerprint recorded yet)"
  fi
  echo ""
  echo "  1) Update          (keep token & models, sync scripts/services)"
  echo "  2) Reinstall       (repair venv & rerun full setup)"
  echo "  3) Quit untouched  (make no changes)"
  read -rp "Choose action [1/2/3]: " ACT_CHOICE
  case "$ACT_CHOICE" in
    1) ACTION="update" ;;
    2) ACTION="reinstall" ;;
    3) echo "Exited without making any changes."; exit 0 ;;
    *) echo "Invalid choice — exiting untouched." >&2; exit 1 ;;
  esac
fi

MODE="${1:-}"
SAVED_NODE_ARGS=()
if [[ -n "$MODE" ]]; then
  shift
elif [[ "$ACTION" == "update" ]]; then
  MODE="$(detect_saved_mode)"
  echo "[update] Detected existing setup mode: ${MODE}"
  if [[ "$MODE" == "--node" || "$MODE" == "--both" ]]; then
    load_saved_node_args
    if [[ ${#SAVED_NODE_ARGS[@]} -gt 0 ]]; then
      echo "[update] Reusing saved node settings: ${SAVED_NODE_ARGS[*]}"
    fi
  fi
else
  echo "=========================================="
  echo "  OpenCode Fleet v2 — Setup Selector"
  echo "=========================================="
  echo "  1) Worker Node        (Ollama + Node Agent + Node Widget)"
  echo "  2) Orchestrator       (OpenCode 4-Mode MCP + Orchestrator Widget)"
  echo "  3) Both               (Controller + Local Worker, e.g. ASUS)"
  echo "  4) Server Worker Node (Headless, no UI, system service + fleet-node CLI)"
  read -rp "Choose setup type [1/2/3/4]: " CHOICE
  case "$CHOICE" in
    1) MODE="--node" ;;
    2) MODE="--orchestrator" ;;
    3) MODE="--both" ;;
    4) MODE="--node-server" ;;
    *) echo "Invalid choice." >&2; exit 1 ;;
  esac
fi

if [[ "$ACTION" == "update" && $# -eq 0 && ${#SAVED_NODE_ARGS[@]} -gt 0 ]]; then
  set -- "${SAVED_NODE_ARGS[@]}"
fi

if [[ "$ACTION" == "reinstall" ]]; then
  echo "[reinstall] Cleaning previous user units & launchers..."
  "${DIR}/uninstall.sh"
fi

repair_if_broken

case "$MODE" in
  --node)
    if [[ ! -f "${STATE_DIR}/node.token" ]]; then
      "${DIR}/pair-key.sh" --node
    fi
    "${DIR}/node/setup-node.sh" "$@"
    save_fingerprint
    ;;
  --node-server|--headless)
    if [[ ! -f "${STATE_DIR}/node.token" ]]; then
      "${DIR}/pair-key.sh" --node
    fi
    "${DIR}/node/setup-node.sh" --headless "$@"
    save_fingerprint
    ;;
  --orchestrator)
    if [[ ! -f "${STATE_DIR}/node.token" ]]; then
      "${DIR}/pair-key.sh" --orchestrator
    fi
    "${DIR}/orchestrator/setup-orchestrator.sh" "$@"
    save_fingerprint
    ;;
  --both)
    if [[ ! -f "${STATE_DIR}/node.token" ]]; then
      "${DIR}/pair-key.sh" --hybrid
    fi
    "${DIR}/orchestrator/setup-orchestrator.sh"
    echo ""
    echo "--- Now setting up local Worker Node ---"
    "${DIR}/node/setup-node.sh" "$@"
    save_fingerprint
    ;;
  -h|--help)
    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
    ;;
  *)
    echo "Unknown option: $MODE (use --node, --node-server, --orchestrator, or --both)" >&2
    exit 1
    ;;
esac

# Always ensure GNOME top-bar extension is installed & enabled on GNOME desktops
if command -v gnome-shell >/dev/null 2>&1 && [[ -f "${DIR}/orchestrator/install-gnome-extension.sh" ]]; then
  chmod +x "${DIR}/orchestrator/install-gnome-extension.sh"
  echo "[top-bar] Ensuring GNOME ● Fleet-Control extension is installed & enabled..."
  "${DIR}/orchestrator/install-gnome-extension.sh" || true
fi

echo "[ok] Installation fingerprint recorded (${CURRENT_FP:0:12})."
