#!/bin/sh
set -eu
APP_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
python3 -m venv "$APP_ROOT/.venv-control-center"
"$APP_ROOT/.venv-control-center/bin/pip" install -r "$APP_ROOT/control_center/requirements.txt"
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications"
ln -sfn "$APP_ROOT/llm-control-center" "$HOME/.local/bin/llm-control-center"
cat > "$HOME/.local/share/applications/llm-control-center.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=LLM Control Center V2
Comment=Floating inference widgets
Exec="$APP_ROOT/llm-control-center"
Icon=utilities-system-monitor
Terminal=false
Categories=Development;System;Monitor;
StartupWMClass=LLM Control Center
DESKTOP
printf '%s\n' 'Installed. Launch: llm-control-center'
