#!/usr/bin/env bash
# ==============================================================================
# update-fleet.sh — One-command Linux updater for OpenCode Fleet v2
#
# Updates an existing Linux Fleet v2 setup to the latest codebase with ZERO
# manual commands — preserves node.token, downloaded Ollama models,
# config/fleet.json, config/masters.json, and task_history.jsonl.
#
# Usage:
#   ./update-fleet.sh             # Full automatic update & restart + test check
#   ./update-fleet.sh --dry-run   # Preview actions without modifying anything
#   ./update-fleet.sh --skip-tests# Update & restart without running unittest
# ==============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${HOME}/.config/fleet-v2"
OC_DIR="${HOME}/.config/opencode"
OC_CMD_DIR="${OC_DIR}/commands"
GEMINI_MCP="${HOME}/.gemini/config/mcp_config.json"
VENV_DIR="${REPO_ROOT}/.venv-fleet"
DRY_RUN=0
SKIP_TESTS=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --skip-tests) SKIP_TESTS=1; shift ;;
    -h|--help)
      sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 1 ;;
  esac
done

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "  [dry-run] $*"
  else
    "$@"
  fi
}

echo "========================================================"
echo "  OpenCode Fleet v2 — Automated Linux Updater"
echo "  Repo: ${REPO_ROOT}"
echo "========================================================"

# 1. Permissions
echo "[1/7] Ensuring executable permissions..."
run chmod +x \
  "${REPO_ROOT}/install.sh" \
  "${REPO_ROOT}/update-fleet.sh" \
  "${REPO_ROOT}/node/node_agent.py" \
  "${REPO_ROOT}/node/node_widget.py" \
  "${REPO_ROOT}/node/setup-node.sh" \
  "${REPO_ROOT}/orchestrator/setup-orchestrator.sh" \
  "${REPO_ROOT}/orchestrator/orchestrator_widget.py" \
  "${REPO_ROOT}/orchestrator/task_assign_popup.py" \
  "${REPO_ROOT}/orchestrator/analyze_assign_popup.py" \
  "${REPO_ROOT}/orchestrator/assign_chooser_popup.py" \
  "${REPO_ROOT}/orchestrator/current_status_window.py" \
  "${REPO_ROOT}/orchestrator/plan_view_window.py" \
  "${REPO_ROOT}/mcp_server/server.py"

# 2. Ensure .venv-fleet & PySide6
echo "[2/7] Checking Python venv (.venv-fleet) & PySide6..."
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  if command -v uv >/dev/null 2>&1; then
    run uv venv "$VENV_DIR"
  else
    run python3 -m venv "$VENV_DIR"
  fi
fi
if [[ "$DRY_RUN" -eq 0 ]] && ! "${VENV_DIR}/bin/python" -c "import PySide6" >/dev/null 2>&1; then
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "${VENV_DIR}/bin/python" PySide6
  else
    "${VENV_DIR}/bin/python" -m pip install -q --upgrade pip PySide6
  fi
fi

# 3. Sync ~/.config/opencode/opencode.json (4 modes, NO fleet-fast, NO agent model locks)
echo "[3/7] Updating ~/.config/opencode/opencode.json & /fleet-status command..."
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "  [dry-run] Sync fleet-plan / fleet-assign / fleet-execute / fleet-analyze (remove fleet-fast & model locks)"
  echo "  [dry-run] Install ${OC_CMD_DIR}/fleet-status.md"
else
  mkdir -p "$OC_DIR" "$OC_CMD_DIR" "$STATE_DIR"
  python3 - "$REPO_ROOT" "${OC_DIR}/opencode.json" <<'PYEOF'
import json, sys
from pathlib import Path

repo = Path(sys.argv[1])
oc_path = Path(sys.argv[2])
cfg = json.loads(oc_path.read_text(encoding="utf-8")) if oc_path.is_file() and oc_path.read_text(encoding="utf-8").strip() else {}
cfg.setdefault("$schema", "https://opencode.ai/config.json")
cfg["default_agent"] = "fleet-plan"

prompts = {
    "fleet-plan": ("Fleet v2 Planning Mode — analyses task, assigns roles/skills/depends_on, builds checklist", "plan.md", 25),
    "fleet-assign": ("Fleet v2 Assignment Mode — chooser popup for Tasks vs Checklist & equal-peer designation", "assign.md", 15),
    "fleet-execute": ("Fleet v2 Execution Mode — runs selected tasks on assigned equal-peer endpoints", "execute.md", 40),
    "fleet-analyze": ("Fleet v2 Analysis Mode — verifies selected checks & prompts recovery on failure", "analyze.md", 20),
}
agents = cfg.setdefault("agents", {})
agents.pop("fleet-fast", None)
for ag_name, (desc, fname, steps) in prompts.items():
    entry = agents.get(ag_name) if isinstance(agents.get(ag_name), dict) else {}
    entry.update({
        "description": desc,
        "mode": "primary",
        "system": (repo / "opencode" / "prompts" / fname).read_text(encoding="utf-8"),
        "steps": steps,
    })
    entry.pop("model", None)  # never lock planning/mode model; OpenCode selection always wins
    agents[ag_name] = entry

mcp = cfg.setdefault("mcp", {})
servers = mcp.setdefault("servers", {})
servers["fleet-v2"] = {
    "type": "local",
    "command": ["/usr/bin/python3", str(repo / "mcp_server" / "server.py")],
}

tmp = oc_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
tmp.replace(oc_path)
print(f"  [OK] Updated {oc_path} (agents: {list(agents.keys())})")
PYEOF
  cp "${REPO_ROOT}/opencode/commands/fleet-status.md" "${OC_CMD_DIR}/fleet-status.md"
fi

# 4. Register fleet-v2 in Antigravity MCP config (~/.gemini/config/mcp_config.json)
echo "[4/7] Syncing Antigravity MCP config (~/.gemini/config/mcp_config.json)..."
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "  [dry-run] Register fleet-v2 in ${GEMINI_MCP}"
else
  python3 - "$REPO_ROOT" "$GEMINI_MCP" <<'PYEOF'
import json, sys
from pathlib import Path

repo = Path(sys.argv[1])
mcp_path = Path(sys.argv[2])
mcp_path.parent.mkdir(parents=True, exist_ok=True)
raw = mcp_path.read_text(encoding="utf-8").strip() if mcp_path.is_file() else ""
cfg = json.loads(raw) if raw else {}
servers = cfg.setdefault("mcpServers", {})
servers["fleet-v2"] = {
    "command": "/usr/bin/python3",
    "args": [str(repo / "mcp_server" / "server.py")],
}
tmp = mcp_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
tmp.replace(mcp_path)
print(f"  [OK] Registered fleet-v2 in {mcp_path}")
PYEOF
fi

# 5. Update GNOME top-bar extension (if GNOME Shell present)
echo "[5/7] Updating GNOME top-bar Fleet-Control extension (if present)..."
if command -v gnome-shell >/dev/null 2>&1 && [[ -x "${REPO_ROOT}/orchestrator/install-gnome-extension.sh" ]]; then
  run bash "${REPO_ROOT}/orchestrator/install-gnome-extension.sh" || true
else
  echo "  [skip] GNOME Shell not detected."
fi

# 6. Reload systemd & restart services / tray UI
echo "[6/7] Restarting Fleet services & desktop UI..."
if command -v systemctl >/dev/null 2>&1; then
  run systemctl --user daemon-reload || true
  if systemctl --user list-unit-files fleet-node-agent.service >/dev/null 2>&1; then
    run systemctl --user restart fleet-node-agent.service || true
    echo "  [OK] Restarted fleet-node-agent.service"
  fi
fi
if [[ -x "${HOME}/.local/bin/fleet-ui" ]]; then
  run "${HOME}/.local/bin/fleet-ui" --no-pill || true
fi

# 7. Record fingerprint & run automated verification tests
echo "[7/7] Recording version fingerprint & running unit tests..."
if [[ "$DRY_RUN" -eq 0 ]]; then
  mkdir -p "$STATE_DIR"
  python3 - "$REPO_ROOT" "${STATE_DIR}/install.sha256" <<'PYEOF'
import hashlib, pathlib, sys
root = pathlib.Path(sys.argv[1])
stamp = pathlib.Path(sys.argv[2])
h = hashlib.sha256()
skip_dirs = {".venv-fleet", "__pycache__", ".git", ".fleet", "docs"}
for p in sorted(root.rglob("*")):
    rel = p.relative_to(root)
    if any(part in skip_dirs for part in rel.parts):
        continue
    if p.is_file() and p.suffix in (".py", ".sh", ".md", ".json", ".js", ".css", ".ps1"):
        if p.name in ("fleet.json", "masters.json", "opencode.json"):
            continue
        h.update(str(rel).encode("utf-8"))
        h.update(p.read_bytes())
stamp.write_text(h.hexdigest() + "\n", encoding="utf-8")
print(f"  [OK] Recorded fingerprint {h.hexdigest()[:12]}")
PYEOF
  if [[ "$SKIP_TESTS" -eq 0 ]]; then
    python3 -m unittest "${REPO_ROOT}/tests/test_fleet_v2.py"
  else
    echo "  [skip] Tests skipped (--skip-tests)."
  fi
else
  echo "  [dry-run] Record install.sha256 & run unittest tests/test_fleet_v2.py"
fi

echo ""
echo "========================================================"
echo "  Update Complete! Restart any open OpenCode session."
echo "========================================================"
