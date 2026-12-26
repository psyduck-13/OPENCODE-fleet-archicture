#!/usr/bin/env bash
# ==============================================================================
# setup-orchestrator.sh — One-command setup for the main OpenCode Orchestrator
# (runs on ASUS controller laptop).
#
# Sets up:
#   1. .venv-fleet with PySide6
#   2. config/fleet.json & config/masters.json (from *.example.json if missing)
#   3. Shared ~/.config/fleet-v2/node.token (prompts if missing)
#   4. ~/.config/opencode/opencode.json with DeepSeek DGX, Nemotron, OpenAI,
#      fleet-v2 MCP server, and the 3 modes: fleet-plan, fleet-execute, fleet-analyze
#   5. systemd user unit + ~/.local/bin/fleet-ui launcher for the Orchestrator Widget
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${REPO_ROOT}/.venv-fleet"
STATE_DIR="${HOME}/.config/fleet-v2"
OC_DIR="${HOME}/.config/opencode"
SYSTEMD_DIR="${HOME}/.config/systemd/user"

echo "[0/5] Checking OpenCode CLI installation..."
if ! command -v opencode >/dev/null 2>&1 && [[ ! -x "${HOME}/.opencode/bin/opencode" ]]; then
  echo "  OpenCode not found — installing OpenCode..."
  curl -fsSL https://opencode.ai/install | bash
else
  echo "  OpenCode already installed."
fi

echo "[1/5] Preparing config files..."
[[ -f "${REPO_ROOT}/config/fleet.json" ]] || cp "${REPO_ROOT}/config/fleet.example.json" "${REPO_ROOT}/config/fleet.json"
[[ -f "${REPO_ROOT}/config/masters.json" ]] || cp "${REPO_ROOT}/config/masters.example.json" "${REPO_ROOT}/config/masters.json"

mkdir -p "$STATE_DIR" "$OC_DIR" "$SYSTEMD_DIR" "${HOME}/.local/bin"
chmod 700 "$STATE_DIR"

TOKEN_FILE="${STATE_DIR}/node.token"
if [[ ! -f "$TOKEN_FILE" ]]; then
  read -rp "Paste shared FLEET_NODE_TOKEN (leave blank to auto-generate): " INPUT_TOK
  if [[ -n "$INPUT_TOK" ]]; then
    printf "%s\n" "$INPUT_TOK" > "$TOKEN_FILE"
  else
    python3 -c "import secrets; print(secrets.token_urlsafe(24))" > "$TOKEN_FILE"
    echo "  Generated token (copy this to every Lenovo node):"
    cat "$TOKEN_FILE"
  fi
  chmod 600 "$TOKEN_FILE"
fi

echo "[2/5] Installing PySide6 into .venv-fleet..."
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

echo "[3/5] Generating ~/.config/opencode/opencode.json (3 modes + 3 masters + fleet-v2 MCP)..."
python3 - "$REPO_ROOT" "${OC_DIR}/opencode.json" <<'PYEOF'
import json, sys
from pathlib import Path

repo = Path(sys.argv[1])
out_path = Path(sys.argv[2])
masters = json.loads((repo / "config/masters.json").read_text(encoding="utf-8")).get("masters", {})
prompts = {
    "plan": (repo / "opencode/prompts/plan.md").read_text(encoding="utf-8"),
    "execute": (repo / "opencode/prompts/execute.md").read_text(encoding="utf-8"),
    "analyze": (repo / "opencode/prompts/analyze.md").read_text(encoding="utf-8"),
    "fast": (repo / "opencode/prompts/fast.md").read_text(encoding="utf-8"),
}

cfg = {
    "$schema": "https://opencode.ai/config.json",
    "default_agent": "fleet-plan",
    "model": f"{masters['deepseek']['provider']}/{masters['deepseek']['model']}",
    "agents": {
        "fleet-plan": {
            "description": "Fleet v2 Planning Mode — analyses task, assigns nodes/models, builds checklist",
            "mode": "primary",
            "system": prompts["plan"],
            "steps": 25,
        },
        "fleet-execute": {
            "description": "Fleet v2 Execution Mode — dispatches plan tasks to Ollama nodes with verify-retry & escalation",
            "mode": "primary",
            "system": prompts["execute"],
            "steps": 40,
        },
        "fleet-analyze": {
            "description": "Fleet v2 Analysis Mode — verifies final work against every checklist item",
            "mode": "primary",
            "system": prompts["analyze"],
            "steps": 20,
        },
        "fleet-fast": {
            "description": "Fleet v2 Fast-Loop Mode — automatically runs auto-plan, auto-execute, and auto-verify for small defined tasks",
            "mode": "primary",
            "system": prompts["fast"],
            "steps": 60,
        },
    },
    "providers": {
        masters["deepseek"]["provider"]: {
            "name": "DeepSeek V4.1 Flash (DGX via LocalAI-Proxy)",
            "package": "@ai-sdk/openai-compatible",
            "settings": {
                "baseURL": masters["deepseek"]["base_url"],
                "apiKey": masters["deepseek"]["api_key"] or "local-zt",
            },
            "models": {
                masters["deepseek"]["model"]: {
                    "name": "DeepSeek V4.1 Flash (DGX 1M)",
                    "limit": {
                        "context": masters["deepseek"]["context_limit"],
                        "output": masters["deepseek"]["output_limit"],
                    },
                }
            },
        }
    },
    "mcp": {
        "servers": {
            "fleet-v2": {
                "type": "local",
                "command": ["/usr/bin/python3", str(repo / "mcp_server/server.py")],
            }
        }
    },
}
sys.path.insert(0, str(repo))
try:
    from orchestrator.app_launcher import build_app_mcp_servers
    cfg["mcp"]["servers"].update(build_app_mcp_servers())
except Exception as exc:
    print(f"  Note: skipped ApplicationMCP auto-registration ({exc})")
out_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
print(f"  Wrote {out_path}")
PYEOF

echo "[4/5] Installing systemd user service & ~/.local/bin/fleet-ui..."
cat <<EOF > "${SYSTEMD_DIR}/fleet-orchestrator-widget.service"
[Unit]
Description=OpenCode Fleet v2 Orchestrator Widget
After=graphical-session.target

[Service]
Type=simple
WorkingDirectory=${REPO_ROOT}
ExecStart=${VENV_DIR}/bin/python ${REPO_ROOT}/orchestrator/orchestrator_widget.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

cat <<EOF > "${HOME}/.local/bin/fleet-ui"
#!/usr/bin/env bash
set -euo pipefail
LOG="\${HOME}/.cache/fleet-orchestrator-widget.log"
mkdir -p "\$(dirname "\$LOG")"
if [[ "\${1:-}" == "--stop" ]]; then
  pkill -f "orchestrator/tray_app.py" 2>/dev/null || true
  pkill -f "orchestrator/orchestrator_widget.py" 2>/dev/null || true
  echo "Fleet Orchestrator widget stopped."
  exit 0
fi
# Use XWayland (xcb) when available so Always-on-Top stays strictly above Terminal/IDE on GNOME Wayland
QT_PLAT="\${QT_QPA_PLATFORM:-xcb}"
if [[ "\${1:-}" == "--foreground" ]]; then
  shift
  exec env QT_QPA_PLATFORM="\$QT_PLAT" "${VENV_DIR}/bin/python" "${REPO_ROOT}/orchestrator/tray_app.py" --mode auto "\$@"
fi
pkill -f "orchestrator/tray_app.py" 2>/dev/null || true
pkill -f "node/node_widget.py" 2>/dev/null || true
pkill -f "orchestrator/orchestrator_widget.py" 2>/dev/null || true
nohup env QT_QPA_PLATFORM="\$QT_PLAT" "${VENV_DIR}/bin/python" "${REPO_ROOT}/orchestrator/tray_app.py" --mode auto "\$@" >"\$LOG" 2>&1 < /dev/null &
PID=\$!
disown "\$PID" 2>/dev/null || true
echo "fleet-ui launched in background (PID \$PID). Single unified tray icon active."
EOF
chmod +x "${HOME}/.local/bin/fleet-ui"
systemctl --user daemon-reload

# Auto-install & enable the native GNOME top-bar `● Fleet-Control` extension when GNOME Shell is present
if command -v gnome-shell >/dev/null 2>&1 && [[ -x "${REPO_ROOT}/orchestrator/install-gnome-extension.sh" ]]; then
  echo "  Installing GNOME top-bar Fleet-Control extension..."
  "${REPO_ROOT}/orchestrator/install-gnome-extension.sh" || true
fi

echo "[5/5] Orchestrator setup complete!"
echo "  • Only remaining manual step: run 'opencode auth login' for NVIDIA Nemotron and/or OpenAI API keys."
echo "  • Launch Fleet-Control backend: fleet-ui --no-pill"
echo "  • Top-bar button: ● Fleet-Control (log out/in once on Wayland if newly installed)"
echo "  • Launch OpenCode: opencode  (press Tab to switch between fleet-plan / fleet-execute / fleet-analyze / fleet-fast)"
