#!/bin/bash
# Install llm-status.service systemd user unit and ~/.local/bin/{llm-status,stop-status}

set -euo pipefail

APP_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
VENV_PYTHON="$APP_ROOT/.venv-control-center/bin/python"
SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_FILE="$SERVICE_DIR/llm-status.service"
BIN_DIR="$HOME/.local/bin"

chmod +x "$APP_ROOT/llm-status" "$APP_ROOT/stop-status"

mkdir -p "$SERVICE_DIR" "$BIN_DIR"

cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=LLM Control Center - Standalone Floating Status Widget
After=graphical-session.target network-online.target
PartOf=graphical-session.target

[Service]
Type=simple
WorkingDirectory=$APP_ROOT
Environment="PATH=$HOME/.opencode/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=$VENV_PYTHON -m control_center.status_app
Restart=on-failure
RestartSec=3
StartLimitIntervalSec=60
StartLimitBurst=3
KillMode=mixed
TimeoutStopSec=10

[Install]
WantedBy=graphical-session.target
EOF

ln -sfn "$APP_ROOT/llm-status" "$BIN_DIR/llm-status"
ln -sfn "$APP_ROOT/stop-status" "$BIN_DIR/stop-status"

systemctl --user daemon-reload

echo "Installed:"
echo "  Service:  $SERVICE_FILE"
echo "  Commands: $BIN_DIR/llm-status"
echo "            $BIN_DIR/stop-status"
echo ""
echo "Usage:"
echo "  llm-status    # Launch or raise the floating LLM Status widget"
echo "  stop-status   # Stop the floating LLM Status widget service"
