# OpenCode Fleet Architect

A self-hosted **OpenCode MCP plugin** and **floating Qt status widget** that lets a cloud architect model (**NVIDIA Nemotron**, **OpenAI GPT / Codex**, or any OpenCode-supported frontier model) orchestrate parallel development and codebase parsing across **4 local laptops connected over ZeroTier VPN** — saving cloud API tokens while keeping all enabled local GPUs/CPUs busy.

## Architecture

```
┌──────────────────────────────────────────────────────────────────────┐
│  OpenCode UI  (agent: fleet-governor · NVIDIA Nemotron / OpenAI GPT) │
└───────────────────────────────┬──────────────────────────────────────┘
                                │ stdio MCP (JSON-RPC)
                                ▼
┌──────────────────────────────────────────────────────────────────────┐
│  local_fleet_mcp/server.py  +  fleet_engine.py                       │
│  • Dynamic work-stealing queue across all enabled online nodes       │
│  • Read-only parallel scouting (context_files, no target_files)      │
│  • Strict 16K context budgeting & automatic local verify-retry loop  │
│  • Reads .control-center/fleet-routing.json live for slot checkboxes │
└───────────┬───────────────┬──────────────────┬───────────────────────┘
            │               │                  │
            ▼               ▼                  ▼
      ASUS (Local)     Lenovo i7 (ZT)    Lenovo GPU 2 (ZT)   Lenovo i9 (ZT)
    Ollama :11434    Colibri :8000 /     Colibri :8000 /     Colibri :8000 /
                     Ollama  :11434      Ollama  :11434      Ollama  :11434

┌──────────────────────────────────────────────────────────────────────┐
│  llm-status floating widget (control_center/status_widget.py)        │
│  • OpenAI card: active OpenCode account + 5h/weekly used & avail     │
│  • Nemotron card: connectivity, RTT latency, live tok/s & tokens     │
│  • Local cards: Start/Stop, live activity bar, enable/disable box    │
└──────────────────────────────────────────────────────────────────────┘
```

## Directory Structure

```text
opencode-fleet-architect/
├── opencode.example.json          # Sanitized OpenCode config template (fleet-governor + MCP)
├── config/
│   └── fleet-routing.example.json # Example per-laptop checkbox routing config
├── local_fleet_mcp/               # OpenCode stdio MCP server & parallel engine
│   ├── server.py                  # MCP protocol server & tool schemas
│   ├── fleet_engine.py            # Work-stealing dispatcher, read-only scout, verify-retry
│   ├── fleet_config.py            # Worker registry, ZeroTier probing, routing persistence
│   └── README.md                  # MCP tool reference
├── control_center/                # Floating llm-status widget & backend monitor
│   ├── status_widget.py           # PySide6 floating widget UI
│   ├── status_app.py              # Standalone widget launcher
│   ├── backend.py                 # Background polling, SSH/systemctl control, telemetry
│   ├── fleet.py                   # OpenCode DB live usage, active accounts, Codex limits
│   └── requirements.txt           # Python dependencies for the widget
├── scripts/
│   ├── link_lenovo_ollama.sh      # Configure Ollama alongside Colibri on Lenovo ZT nodes
│   └── control-center/            # Installer, SSH, sudoers & user-service templates
├── tests/
│   ├── test_local_fleet_mcp.py    # MCP engine, work-stealing, checkbox & protocol tests
│   └── control_center/            # Widget & backend unit tests
└── *.py                           # Shared root telemetry/orchestrator modules
```

## Prerequisites

- **Linux** host (controller laptop, e.g. ASUS) running Python 3.10+
- **[OpenCode](https://opencode.ai)** CLI/UI installed (`~/.opencode/bin/opencode`)
- **ZeroTier VPN** connecting your controller and worker laptops
- **Ollama** on the controller (`127.0.0.1:11434`) and **Colibri** (`:8000`) and/or **Ollama** (`:11434`) on each worker laptop
- Passwordless **SSH** keys configured from controller to each worker laptop (see `scripts/control-center/ssh-config.example`)
- OpenCode auth configured for **NVIDIA** and/or **OpenAI** (`opencode auth login`)

## Quick Setup (Replicate from Scratch)

### 1. Clone and create the Python environment

```bash
git clone <your-repo-url> opencode-fleet-architect
cd opencode-fleet-architect

python3 -m venv .venv-control-center
.venv-control-center/bin/pip install -r control_center/requirements.txt
```

### 2. Configure OpenCode (`opencode.json`)

Copy the example config and replace the placeholder paths and ZeroTier IPs with your own:

```bash
cp opencode.example.json opencode.json
# Edit opencode.json:
#  - Update /REPLACE_WITH_ABSOLUTE_PATH/opencode-fleet-architect/local_fleet_mcp/server.py
#  - Update each worker's ZeroTier IP (baseURL) and model names
```

Create API key files for any Colibri endpoints (never commit these!):

```bash
mkdir -p ~/.config/opencode/colibri-keys
chmod 700 ~/.config/opencode/colibri-keys
echo "YOUR_I7_KEY" > ~/.config/opencode/colibri-keys/i7.key
echo "YOUR_I9_KEY" > ~/.config/opencode/colibri-keys/i9.key
echo "YOUR_GPU2_KEY" > ~/.config/opencode/colibri-keys/gpu2.key
chmod 600 ~/.config/opencode/colibri-keys/*.key
```

To make `fleet-governor` and `local-fleet` available from **any** project directory, merge the `agents.fleet-governor` and `mcp.servers.local-fleet` sections into `~/.config/opencode/opencode.json`.

### 3. Configure SSH & sudoers for remote Start/Stop (optional)

1. Copy `scripts/control-center/ssh-config.example` into `~/.ssh/config` and update host IPs/usernames.
2. Run `scripts/control-center/prepare-ssh.sh` to verify SSH host keys and connectivity.
3. For local `ollama.service` control without password prompts, review `scripts/control-center/ollama.sudoers.example` and install via `sudo visudo -f /etc/sudoers.d/llm-ollama`.

### 4. Optional: Link Ollama alongside Colibri on Lenovo worker laptops

If your worker laptops also have Ollama installed:

```bash
# Configure systemd drop-in (0.0.0.0:11434), sudoers, UFW (ZeroTier subnet only) & OpenCode providers
./scripts/link_lenovo_ollama.sh

# Switch all 3 workers to Ollama (stops Colibri first to avoid VRAM collisions)
./scripts/link_lenovo_ollama.sh --switch ollama

# Switch back to Colibri anytime
./scripts/link_lenovo_ollama.sh --switch colibri
```

### 5. Install and launch the `llm-status` floating widget

```bash
./scripts/control-center/install-status-service.sh
systemctl --user status llm-status.service
```

The widget provides:
- **OpenAI GPT card**: active OpenCode account, 5h/weekly **used & available** limits (via unbuffered `codex app-server` JSON-RPC)
- **NVIDIA Nemotron card**: connectivity, RTT latency, live `tok/s`, requests, tokens, and activity bar (read-only from `~/.local/share/opencode/opencode.db`)
- **Local LLM cards**: Start/Stop buttons with visual feedback, live activity bars, and **enable/disable checkboxes** persisted to `.control-center/fleet-routing.json`

### 6. Use in OpenCode

```bash
cd /path/to/your-project
opencode
```

Press **`Tab`** inside OpenCode to switch to the **`fleet-governor`** agent. Unchecked laptops in `llm-status` are automatically skipped with zero errors.

## Available MCP Tools

| Tool | Purpose |
|---|---|
| `fleet_status` | Live health, ZeroTier latency, enabled slots, and ready models |
| `fleet_dispatch_parallel` | Work-stealing parallel execution across all enabled online nodes (supports both **write** tasks with disjoint `target_files` and **read-only** `scout` tasks with overlapping `context_files`) |
| `fleet_run_task` | Single governed task with automated local verify-and-retry |
| `fleet_race_solve` | Best-of-N parallel racing across 3–4 nodes using `verify_cmd` |
| `fleet_local_scout` | Cheap read-only codebase summary to save cloud tokens |
| `fleet_apply_result` | Atomically apply staged candidate files after diff review |
| `fleet_control_node` | Start/stop a local node (`asus`, `i7`, `i9`, `gpu2`) |

## Running Tests

```bash
QT_QPA_PLATFORM=offscreen .venv-control-center/bin/python -m unittest -v \
  tests/test_local_fleet_mcp.py \
  tests/control_center/test_status_widget.py \
  tests/control_center/test_backend.py
```

## Security Notes

- Never commit `opencode.json`, `.env`, `*.key`, `colibri-keys/`, or `.control-center/` (all excluded in `.gitignore`).
- `local_fleet_mcp` rejects path traversal (`../`) and any absolute path outside the active `workspace_dir`.
- `control_center/fleet.py` reads `~/.local/share/opencode/opencode.db` strictly read-only (`mode=ro`) and never exposes raw tokens or API keys.
