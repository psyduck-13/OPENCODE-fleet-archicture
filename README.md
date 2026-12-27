# OpenCode Fleet v2 (Ollama-Only Automated Cluster)

Config-driven **OpenCode 3-mode MCP orchestrator** and **PySide6 floating status/control widgets** for managing a multi-laptop **ZeroTier Ollama cluster** — with one-command automated setup, live telemetry, remote model switching, and selectable Master models.

## Features

- **Automated Setup (`./install.sh`)**:
  - Detects existing installations, verifies SHA-256 codebase fingerprint against `~/.config/fleet-v2/install.sha256`, and offers **`Update`**, **`Reinstall`**, or **`Quit untouched`**.
  - Supports **Worker Node (`--node`)**, **Orchestrator (`--orchestrator`)**, and **Hybrid (`--both`)**.
  - Auto-installs OpenCode CLI (orchestrator/hybrid), Ollama (node), `PySide6` (supports both `uv` and `pip`/`ensurepip`), systemd user units, passwordless sudoers, and ZeroTier firewall rules.
- **Dedicated Tooling**:
  - `pair-key.sh` — Shared bearer token pairing (`--orchestrator`, `--node`, `--hybrid`), saved with `0600` permissions.
  - `sync-ollama-models.sh` — Declarative Ollama model manager (`DESIRED_MODELS` list, `--dry-run`, `--prune`, `--add`, `--remove`).
  - `uninstall.sh` — Clean removal (`--purge`, `--system`, `--all`; keeps Ollama & downloaded models).
- **Worker Node Widget (`node-setup`)**:
  - Standardized 5-state badges: `NotAvailable` · `NotEnabled` · `ON-(invoked)` · `ON-(idle)` · `ON-(running)`.
  - Circular speedometer gauges for **CPU / GPU (VRAM) / RAM** + vertical red **Temperature (°C)** bar.
  - Compact **Active User** strip showing system name & IP currently using the node.
  - **Orchestrator Engagement Toggle** (`ORCHESTRATOR: ENGAGED` ↔ `DISABLED (LOCAL)` unlocking **Terminal** with automatic `OLLAMA_HOST`).
  - Strictly separated controls: **`↻` Refresh**, **`Start`**, **`Stop`** (with `ollama serve` fallback), **`Load`**, **`Unload`**, translucent readable model dropdown, animated feedback bar, **`On Top` / `Float`** button (XWayland `xcb`), and system tray menu (`Show` / `Refresh` / `Always on Top` / `Quit`).
- **Orchestrator Widget (`fleet-ui`)**:
  - **3-way Master selector** (`DeepSeek DGX` / `NVIDIA Nemotron` / `OpenAI GPT`) synced live to OpenCode MCP.
  - Displays **all 3 Masters' stats simultaneously**, with dedicated **`↻` Refresh** and **`Probe`** buttons (with always-on-top **Probe Result popup**).
  - Inactive Master rows stay flat/static unless probed/refreshed.
  - **Auto-sorting node cards** (Involved → Online → Offline) with live checkboxes, `Ollama: RUNNING · Loaded: <model>` status, live model sync across both widgets, per-node **`↻`** & **`Probe`** popup, **`Start`/`Stop`**, **`Load`/`Unload`** (with direct Ollama fallback), and `On Top` / tray menu.
- **3-Mode OpenCode MCP (`mcp_server/`)**:
  - **Planning (`fleet-plan`)** → saves task breakdown & verification checklist to `.fleet/plan.json`.
  - **Execution (`fleet-execute`)** → dispatches to enabled/online/unlocked Ollama nodes with automatic `verify → feedback-retry → switch-model → escalate-to-master` (uses `PYTHONDONTWRITEBYTECODE=1`).
  - **Analysis (`fleet-analyze`)** → re-runs every checklist command and records pass/fail evidence.

## Quick Start

```bash
# Interactive setup (auto-detects existing installs, verifies version, offers Update/Reinstall/Quit)
./install.sh

# Direct flags
./install.sh --orchestrator
./install.sh --node --node-id lenovo-i9 --name Lenovo_P14-i9 --ip 10.206.180.49
./install.sh --both --node-id asus-tuf --name ASUS-TUF --ip 10.206.180.21

# Launch widgets (run in background with top system tray icon)
fleet-ui       # Orchestrator Widget (ASUS)
node-setup     # Node Widget (every worker laptop)

# Token pairing & model sync
./pair-key.sh
./sync-ollama-models.sh

# OpenCode login (only manual step for Nemotron / OpenAI)
opencode auth login
opencode       # press Tab to switch between fleet-plan / fleet-execute / fleet-analyze
```

## Windows Setup (PowerShell)

Windows equivalents of all setup, pairing, model-sync, diagnostic, and uninstall scripts are included:

```powershell
# Interactive setup
.\install.ps1

# Direct flags
.\install.ps1 -Orchestrator
.\install.ps1 -Node -NodeId raja-win -NodeName RAJA -NodeIp 10.206.180.228
.\install.ps1 -Both -NodeId raja-win -NodeName RAJA -NodeIp 10.206.180.228

# Pair shared bearer token, sync Ollama models, or diagnose local node
.\pair-key.ps1
.\sync-ollama-models.ps1
.\diagnose-node.ps1

# Launch widgets (added to %USERPROFILE%\.local\bin)
fleet-ui       # Orchestrator Widget
node-setup     # Worker Node Widget
```

## Tests

```bash
python3 -m unittest -v tests/test_fleet_v2.py
```

## Security Notes

- Never commit `config/fleet.json`, `config/masters.json`, `opencode.json`, `*.token`, or `*.key` (excluded in `.gitignore`).
- `node_agent.py` enforces bearer-token authentication on ZeroTier endpoints and rejects remote control with `HTTP 403` when disabled by the node owner.
