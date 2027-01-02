#!/usr/bin/env bash
# ==============================================================================
# setup-node.sh — One-command automated setup for an Ollama Worker Node laptop
# (Lenovo i9, Lenovo i7, ASUS, or any Linux node on ZeroTier).
#
# Usage:
#   ./node/setup-node.sh
#   ./node/setup-node.sh --node-id lenovo-i9 --name Lenovo_P14-i9 --ip 10.206.180.49
#   ./node/setup-node.sh --headless --node-id srv-gpu1 --name GPU-Server-1 --ip 10.206.180.77
#   ./node/setup-node.sh --server --node-id srv-gpu1 --name GPU-Server-1 --pull-models
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
STATE_DIR="${HOME}/.config/fleet-v2"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
VENV_DIR="${REPO_ROOT}/.venv-fleet"
AGENT_PORT="${FLEET_NODE_PORT:-9100}"
OLLAMA_PORT="${FLEET_OLLAMA_PORT:-11434}"
ZT_SUBNET="${FLEET_ZT_SUBNET:-10.206.180.0/24}"

NODE_ID=""
NODE_NAME=""
NODE_IP=""
PULL_MODELS=0
HEADLESS=0
MODELS=("qwen2.5-coder:14b" "qwen3:14b" "gpt-oss:20b" "gemma4:12b" "devstral-small-2:24b")

while [[ $# -gt 0 ]]; do
  case "$1" in
    --node-id) NODE_ID="$2"; shift 2 ;;
    --name) NODE_NAME="$2"; shift 2 ;;
    --ip) NODE_IP="$2"; shift 2 ;;
    --pull-models) PULL_MODELS=1; shift ;;
    --headless|--server) HEADLESS=1; shift ;;
    -h|--help)
      sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 1 ;;
  esac
done

detect_zt_ip() {
  if command -v ip >/dev/null 2>&1; then
    ip -4 -o addr show 2>/dev/null | awk '$2 ~ /^zt/ {split($4,a,"/"); print a[1]; exit}'
  fi
}

[[ -n "$NODE_ID" ]] || read -rp "Node ID (e.g. lenovo-i9, srv-gpu1, asus-tuf): " NODE_ID
[[ -n "$NODE_NAME" ]] || read -rp "Display Name (e.g. Lenovo_P14-i9, GPU-Server-1): " NODE_NAME
if [[ -z "$NODE_IP" ]]; then
  AUTO_IP="$(detect_zt_ip || true)"
  if [[ -n "$AUTO_IP" ]]; then
    echo "  Auto-detected ZeroTier IP: ${AUTO_IP}"
    NODE_IP="$AUTO_IP"
  else
    read -rp "ZeroTier IP to bind (e.g. 10.206.180.49 or 0.0.0.0): " NODE_IP
  fi
fi

echo "[1/6] Checking Ollama..."
if ! command -v ollama >/dev/null 2>&1; then
  echo "  Installing Ollama..."
  curl -fsSL https://ollama.com/install.sh | sh
fi

echo "[2/6] Configuring Ollama systemd drop-in & passwordless sudoers..."
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo tee /etc/systemd/system/ollama.service.d/zz-99-fleet-v2.conf >/dev/null <<EOF
[Service]
Environment="OLLAMA_HOST=0.0.0.0:${OLLAMA_PORT}"
Environment="OLLAMA_CONTEXT_LENGTH=16384"
Environment="OLLAMA_NUM_PARALLEL=1"
Environment="OLLAMA_MAX_LOADED_MODELS=1"
Environment="OLLAMA_KEEP_ALIVE=15m"
EOF

USER_NAME="$(whoami)"
SYSTEMCTL_BIN="$(command -v systemctl || echo /usr/bin/systemctl)"
TMP_SUDO="$(mktemp)"
cat <<EOF > "$TMP_SUDO"
${USER_NAME} ALL=(root) NOPASSWD: ${SYSTEMCTL_BIN} start ollama.service, ${SYSTEMCTL_BIN} stop ollama.service, ${SYSTEMCTL_BIN} restart ollama.service, ${SYSTEMCTL_BIN} status ollama.service, ${SYSTEMCTL_BIN} show ollama.service
EOF
sudo visudo -cf "$TMP_SUDO" >/dev/null
sudo install -m 0440 -o root -g root "$TMP_SUDO" /etc/sudoers.d/fleet-v2-ollama
rm -f "$TMP_SUDO"
sudo systemctl daemon-reload
sudo systemctl enable ollama.service
sudo systemctl restart ollama.service

if command -v ufw >/dev/null 2>&1 && sudo ufw status | grep -q "Status: active"; then
  echo "[3/6] Allowing ZeroTier subnet (${ZT_SUBNET}) on ports ${AGENT_PORT} & ${OLLAMA_PORT}..."
  sudo ufw allow from "${ZT_SUBNET}" to any port "${AGENT_PORT}" proto tcp comment "Fleet v2 Node Agent" >/dev/null
  sudo ufw allow from "${ZT_SUBNET}" to any port "${OLLAMA_PORT}" proto tcp comment "Fleet v2 Ollama API" >/dev/null
else
  echo "[3/6] UFW inactive or missing — skipping firewall rule."
fi

echo "[4/6] Setting up shared bearer token..."
mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"
TOKEN_FILE="${STATE_DIR}/node.token"
if [[ ! -f "$TOKEN_FILE" ]]; then
  read -rp "Paste shared FLEET_NODE_TOKEN (leave blank to auto-generate): " INPUT_TOK
  if [[ -n "$INPUT_TOK" ]]; then
    printf "%s\n" "$INPUT_TOK" > "$TOKEN_FILE"
  else
    python3 -c "import secrets; print(secrets.token_urlsafe(24))" > "$TOKEN_FILE"
    echo "  Generated token (copy this to your orchestrator & other nodes):"
    cat "$TOKEN_FILE"
  fi
  chmod 600 "$TOKEN_FILE"
fi

# Always install the zero-dependency `fleet-node` terminal CLI (works on both server & desktop)
mkdir -p "${HOME}/.local/bin"
chmod +x "${REPO_ROOT}/node/fleet_node_cli.py"
cat <<EOF > "${HOME}/.local/bin/fleet-node"
#!/usr/bin/env bash
exec /usr/bin/python3 "${REPO_ROOT}/node/fleet_node_cli.py" "\$@"
EOF
chmod +x "${HOME}/.local/bin/fleet-node"
if [[ -d /usr/local/bin ]] && command -v sudo >/dev/null 2>&1; then
  sudo ln -sf "${HOME}/.local/bin/fleet-node" /usr/local/bin/fleet-node 2>/dev/null || true
fi

if [[ "$HEADLESS" -eq 1 ]]; then
  echo "[5/6] Headless Server mode — installing system-level fleet-node-agent.service (no UI / no PySide6)..."
  # Remove any old user-level agent unit to avoid port conflicts
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now fleet-node-agent.service 2>/dev/null || true
  fi
  sudo tee /etc/systemd/system/fleet-node-agent.service >/dev/null <<EOF
[Unit]
Description=OpenCode Fleet v2 Headless Worker Node Agent (${NODE_NAME})
After=network-online.target ollama.service
Wants=network-online.target

[Service]
Type=simple
User=${USER_NAME}
Environment="HOME=${HOME}"
Environment="FLEET_NODE_PORT=${AGENT_PORT}"
WorkingDirectory=${REPO_ROOT}
ExecStart=/usr/bin/python3 "${REPO_ROOT}/node/node_agent.py" --node-id "${NODE_ID}" --node-name "${NODE_NAME}" --bind "${NODE_IP}" --port "${AGENT_PORT}"
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable fleet-node-agent.service
  sudo systemctl restart fleet-node-agent.service
else
  echo "[5/6] Setting up Python venv (PySide6) and systemd user services..."
  if [[ ! -d "$VENV_DIR" ]]; then
    if command -v uv >/dev/null 2>&1; then
      uv venv "$VENV_DIR"
    else
      python3 -m venv "$VENV_DIR"
    fi
  fi
  if ! "${VENV_DIR}/bin/python" -c "import PySide6" >/dev/null 2>&1; then
    if command -v uv >/dev/null 2>&1; then
      uv pip install --python "${VENV_DIR}/bin/python" PySide6
    elif [[ -x "${VENV_DIR}/bin/pip" ]]; then
      "${VENV_DIR}/bin/pip" install -q --upgrade pip PySide6
    else
      "${VENV_DIR}/bin/python" -m ensurepip --upgrade
      "${VENV_DIR}/bin/python" -m pip install -q --upgrade pip PySide6
    fi
  else
    echo "  PySide6 already installed in .venv-fleet."
  fi

  mkdir -p "$SYSTEMD_DIR"
  cat <<EOF > "${SYSTEMD_DIR}/fleet-node-agent.service"
[Unit]
Description=OpenCode Fleet v2 Worker Node Agent (${NODE_NAME})
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_ROOT}
ExecStart=/usr/bin/python3 "${REPO_ROOT}/node/node_agent.py" --node-id "${NODE_ID}" --node-name "${NODE_NAME}" --bind "${NODE_IP}" --port "${AGENT_PORT}"
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

  cat <<EOF > "${SYSTEMD_DIR}/fleet-node-widget.service"
[Unit]
Description=OpenCode Fleet v2 Node Widget (${NODE_NAME})
After=graphical-session.target fleet-node-agent.service

[Service]
Type=simple
WorkingDirectory=${REPO_ROOT}
ExecStart=${VENV_DIR}/bin/python ${REPO_ROOT}/node/node_widget.py --agent-url http://127.0.0.1:${AGENT_PORT}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

  rm -f "${HOME}/.local/bin/fleet-node-ui"
  cat <<EOF > "${HOME}/.local/bin/node-setup"
#!/usr/bin/env bash
set -euo pipefail
LOG="\${HOME}/.cache/fleet-node-widget.log"
mkdir -p "\$(dirname "\$LOG")"
systemctl --user start fleet-node-agent.service 2>/dev/null || true
if [[ "\${1:-}" == "--stop" ]]; then
  pkill -f "orchestrator/tray_app.py" 2>/dev/null || true
  pkill -f "node/node_widget.py" 2>/dev/null || true
  echo "Fleet Node widget stopped."
  exit 0
fi
# Use XWayland (xcb) when available so Always-on-Top stays strictly above Terminal/IDE on GNOME Wayland
QT_PLAT="\${QT_QPA_PLATFORM:-xcb}"
if [[ "\${1:-}" == "--foreground" ]]; then
  shift
  exec env QT_QPA_PLATFORM="\$QT_PLAT" "${VENV_DIR}/bin/python" "${REPO_ROOT}/orchestrator/tray_app.py" --mode auto --agent-url "http://127.0.0.1:${AGENT_PORT}" "\$@"
fi
pkill -f "orchestrator/tray_app.py" 2>/dev/null || true
pkill -f "node/node_widget.py" 2>/dev/null || true
pkill -f "orchestrator/orchestrator_widget.py" 2>/dev/null || true
nohup env QT_QPA_PLATFORM="\$QT_PLAT" "${VENV_DIR}/bin/python" "${REPO_ROOT}/orchestrator/tray_app.py" --mode auto --agent-url "http://127.0.0.1:${AGENT_PORT}" "\$@" >"\$LOG" 2>&1 < /dev/null &
PID=\$!
disown "\$PID" 2>/dev/null || true
echo "node-setup launched in background (PID \$PID). Single unified tray icon active."
EOF
  chmod +x "${HOME}/.local/bin/node-setup"

  systemctl --user daemon-reload
  systemctl --user enable fleet-node-agent.service
  systemctl --user restart fleet-node-agent.service

  # Auto-install & enable the native GNOME top-bar `● Fleet-Control` extension when GNOME Shell is present
  if command -v gnome-shell >/dev/null 2>&1 && [[ -x "${REPO_ROOT}/orchestrator/install-gnome-extension.sh" ]]; then
    echo "  Installing GNOME top-bar Fleet-Control extension..."
    "${REPO_ROOT}/orchestrator/install-gnome-extension.sh" || true
  fi
fi

if [[ "$PULL_MODELS" -eq 1 ]]; then
  echo "[6/6] Pulling default Ollama models..."
  PULL_HOST="127.0.0.1:${OLLAMA_PORT}"
  if [[ -n "$NODE_IP" && "$NODE_IP" != "0.0.0.0" ]]; then
    PULL_HOST="${NODE_IP}:${OLLAMA_PORT}"
  fi
  for m in "${MODELS[@]}"; do
    echo "  -> ollama pull $m"
    OLLAMA_HOST="$PULL_HOST" ollama pull "$m"
  done
else
  echo "[6/6] Skipping model pulls (pass --pull-models to download the 5 default models)."
fi

echo ""
echo "Node setup complete for ${NODE_NAME} (${NODE_IP}:${AGENT_PORT})."
if [[ "$HEADLESS" -eq 1 ]]; then
  echo "  • Mode:          HEADLESS SERVER (system service, no UI)"
  echo "  • Agent status:  sudo systemctl status fleet-node-agent.service"
  echo "  • Terminal CLI:  fleet-node status | enable | disable | start | stop | models | model <name> | unload"
else
  echo "  • Agent status:  systemctl --user status fleet-node-agent.service"
  echo "  • Terminal CLI:  fleet-node status | enable | disable | start | stop | models | model <name> | unload"
  echo "  • Launch widget: node-setup"
fi
