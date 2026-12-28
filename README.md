# OpenCode Fleet v2 (Equal-Peer Role-Based Orchestrator)

Config-driven **OpenCode 4-mode MCP orchestrator** (`fleet-plan` → `fleet-assign` → `fleet-execute` → `fleet-analyze`) and **unified PySide6 floating control widgets** for coordinating **Online / Cloud / Pro models** (`NVIDIA`, `OpenAI GPT`, `Antigravity agy-cli`) alongside a **ZeroTier local cluster** (`DeepSeek DGX` and Ollama worker laptops).

---

## Architecture

```mermaid
flowchart LR
    subgraph TopBar["GNOME Top Bar"]
        NC["● Node-Control (top-left)"]
        FC["● Fleet-Control (top-right)"]
    end

    subgraph Online["Online / Cloud / Pro Endpoints"]
        NV["NVIDIA (model + effort)"]
        OA["OpenAI GPT (model + effort)"]
        AG["Antigravity agy-cli (model + effort)"]
    end

    subgraph OC["OpenCode + Fleet v2 MCP"]
        PLAN["fleet-plan"]
        ASSIGN["fleet-assign"]
        EXEC["fleet-execute"]
        AN["fleet-analyze"]
        STATE[".fleet/plan.json · .fleet/STATUS.md · task_history.jsonl"]
    end

    subgraph Local["Local ZeroTier Endpoints"]
        DS["DeepSeek DGX"]
        ZT["Ollama ZeroTier Nodes (load/unload/toggle)"]
    end

    NV & OA & AG <--> OC
    OC <--> DS & ZT
    OC <--> STATE
    FC -->|"1. Config · 2. Plan · 3. Assignment · 4. Graph · 5. Status"| STATE
```

### Core Design Principles
- **Equal-peer execution (no master/slave):** Whichever model is selected in OpenCode does the planning in `fleet-plan`. During execution and verification, every enabled endpoint is treated as an equal peer — the user chooses who handles each task and check. Cards and graph nodes highlight **only** when actively streaming or probing.
- **Role-based task planning:** `fleet-plan` assigns required roles (`coding`, `graphics`, `math`, `research`, `analyzer`, `cad`, `pcb`, `general`), `skills_needed`, and `depends_on` relationships to each task, plus a verification checklist — all starting with empty `assigned_endpoints: []`.
- **Single endpoint per task/check:** Each task or check slot holds 1 endpoint; the same endpoint can be reused across multiple tasks in series.
- **Strict user dispatch & partial batches:** `fleet-execute` runs **only** the selected assigned tasks on the exact endpoint you picked (no silent fallback to another model). You can execute a subset first and assign the remaining tasks later.
- **Per-endpoint model & effort controls:** `NVIDIA`, `OpenAI`, and `Antigravity` cards each expose independent model dropdowns and **Effort** selectors (`default`, `low`, `medium`, `high`, `xhigh`, `max`).
- **Live Antigravity bridge (`mcp_server/antigravity_bridge.py`):** Runs headless `agy -p` using your authenticated Google AI Pro CLI session (no `GEMINI_API_KEY` required), passes selected `--model` and `--effort`, displays live `agy usage` percentages, and handles 60s quota cooldowns.

---

## End-to-End Workflow

1. **Configure (`Fleet-Control → 1. Open Config`)**
   - Enable/disable which **Online** (`NVIDIA`, `OpenAI`, `Antigravity`) and **Local ZeroTier** (`DeepSeek DGX`, Ollama nodes) endpoints are allowed in the orchestrator, and select each online endpoint's model and effort.
   - Toggle **Analysis** to reveal per-endpoint **Probe** and refresh controls for connection debugging and quota updates.
   - Only enabled endpoints appear in assignment popups.

2. **Plan (`fleet-plan`)**
   - In OpenCode, select any model you want to plan with, switch to `fleet-plan`, and describe the problem.
   - Saves `.fleet/plan.json` containing the task breakdown, role badges, skills, dependencies (`depends_on`), and verification checklist — with all slots empty by default.

3. **Assign (`fleet-assign` or `Fleet-Control → 3. Assignment`)**
   - `AssignChooserPopup` asks whether to assign **Tasks (`Assign & Execute`)** or **Checklist (`Assign & Verify`)**.
   - Drag or click **1 endpoint** into each task/check slot.
   - Check a subset of tasks/checks to run now, or select all assigned. Tasks with unmet `depends_on` dependencies stay locked until their prerequisites pass (enforced in both UI and backend).

4. **Execute (`fleet-execute`)**
   - Runs only the selected assigned batch on your chosen endpoints.
   - Continuously updates `.fleet/STATUS.md` with live tags:
     `PENDING` · `ONGOING` · `CORRECTLY COMPLETED` · `PARTIALLY COMPLETED (HAS BUGS)` · `RETRY (try #N)` · `BUG FIX (try #N)`
   - Logs completion efficiency and failure metrics to `~/.config/fleet-v2/task_history.jsonl` (with aggregated summary in `task_history_summary.json`).
   - When the batch finishes, prompts you to return to `fleet-assign` for remaining tasks or move to `fleet-analyze`.

5. **Analyze & Recover (`fleet-analyze`)**
   - Runs only the checks assigned to your chosen endpoints and marks each `VERIFIED`, `VALIDATION FAILED`, or `manual_review`.
   - If a check fails, `AnalyzeAssignPopup` lets you pick an endpoint and one of three recovery actions per failed check:
     - **Recheck** — re-verify using a different user-selected endpoint
     - **Fix Mistake** — run a targeted fix in `fleet-execute` via the selected endpoint
     - **Redo Task** — reset the linked task to `pending` so another endpoint/model redoes it

6. **Track Live Anytime**
   - **`Fleet-Control → 2. Plan`** — task cards with descriptions, role badges, and skills
   - **`Fleet-Control → 4. Graph View`** — live animated traffic flow between OpenCode, Online endpoints (left), and Local ZeroTier nodes (right)
   - **`Fleet-Control → 5. Status`** — multi-session progress bars, task/check tables, tries, tags, and failure explanations
   - **OpenCode `/fleet-status`** — opens the live-updated `.fleet/STATUS.md` report in a separate tab

---

## GNOME Top-Bar Controls & Unified UI

All Fleet-Control windows share one frameless dark rounded design system (`orchestrator/ui_theme.py`: `#0E141B` shell, `#131C27` cards, `#223042` borders, drag-anywhere header, compact `×` close button):

- **`● Node-Control` (top-left):** Opens local worker node graph & inspect widgets at the top-left corner of the screen.
- **`● Fleet-Control` (top-right):** 5-item menu spawning orchestrator widgets at the top-right corner:
  1. `Open Config` — `OrchInspectWindow` (online/local toggles, model & effort dropdowns, domains, mode badge, Abort / Clear Flag, analysis probe mode)
  2. `Plan` — `PlanViewWindow`
  3. `Assignment` — `AssignChooserPopup` / `TaskAssignPopup` / `AnalyzeAssignPopup`
  4. `Graph View` — `OrchGraphWindow`
  5. `Status` — `CurrentStatusWindow`

---

## Features & Tooling

- **Automated Setup (`./install.sh`)**:
  - Detects existing installs via SHA-256 fingerprint (`~/.config/fleet-v2/install.sha256`) and offers **`Update`**, **`Reinstall`**, or **`Quit untouched`**.
  - Supports **Worker Node (`--node`)**, **Orchestrator (`--orchestrator`)**, and **Hybrid (`--both`)**.
  - Auto-installs OpenCode CLI, Ollama (node), `PySide6`, systemd user units, sudoers, and ZeroTier firewall rules.
- **Zero-Manual Linux Updater (`./update-fleet.sh`)**: Updates an existing Linux setup in one command (supports `--dry-run`).
- **Dedicated Scripts**:
  - `pair-key.sh` — Shared bearer token pairing (`0600` permissions).
  - `sync-ollama-models.sh` — Declarative Ollama model manager (`--dry-run`, `--prune`, `--add`, `--remove`).
  - `uninstall.sh` — Clean removal (`--purge`, `--system`, `--all`; preserves Ollama & downloaded models).
- **Worker Node Widget (`node-setup`)**:
  - 5-state badges (`NotAvailable` · `NotEnabled` · `ON-(invoked)` · `ON-(idle)` · `ON-(running)`), CPU/GPU/RAM gauges, temperature bar, active user strip, orchestrator engagement toggle, and `Start`/`Stop`/`Load`/`Unload` controls.

---

## Quick Start

```bash
# Interactive setup (auto-detects existing installs)
./install.sh

# Direct flags
./install.sh --orchestrator
./install.sh --node --node-id lenovo-i9 --name Lenovo_P14-i9 --ip 10.206.180.49
./install.sh --both --node-id asus-tuf --name ASUS-TUF --ip 10.206.180.21

# Update an existing Linux installation
./update-fleet.sh

# Launch widgets
fleet-ui --no-pill   # Orchestrator desktop tray + GNOME top-bar bridge
node-setup           # Node Widget (every worker laptop)

# Token pairing & model sync
./pair-key.sh
./sync-ollama-models.sh

# OpenCode login & run
opencode auth login
opencode             # Tab between fleet-plan / fleet-assign / fleet-execute / fleet-analyze
```

## Setup Guide

### First-Time Install
Run on each machine depending on its role:

```bash
git clone <repo-url> opencode-fleet-architect
cd opencode-fleet-architect
git checkout feat/task-role-assignment

# Interactive wizard (recommended)
./install.sh

# Or pass flags directly:
./install.sh --orchestrator                                                    # main orchestrator machine
./install.sh --node --node-id lenovo-i9 --name Lenovo_P14-i9 --ip <ZT_IP>      # worker laptop
./install.sh --both --node-id asus-tuf --name ASUS-TUF --ip <ZT_IP>            # orchestrator + worker
```

What `./install.sh` sets up automatically:
- OpenCode CLI (orchestrator/hybrid), Ollama (node/hybrid), Python venv (`.venv-fleet`) with `PySide6`
- Systemd user unit `fleet-node-agent.service` and GNOME top-bar extension (`fleet-control@opencode-fleet`)
- Passwordless sudoers rules and ZeroTier firewall allowance (where applicable)
- SHA-256 install fingerprint in `~/.config/fleet-v2/install.sha256`

After install:
1. Pair the shared bearer token across orchestrator and worker nodes:
   ```bash
   ./pair-key.sh
   ```
2. Sync desired Ollama models on each worker node:
   ```bash
   ./sync-ollama-models.sh
   ```
3. Authenticate online endpoints:
   - **NVIDIA / OpenAI:** `opencode auth login`
   - **Antigravity (Google AI Pro, no API key needed):** run `agy` once and sign in via browser.

### Updating an Existing Installation
If an older version is already installed on Linux, run the zero-manual updater:

```bash
git pull origin feat/task-role-assignment
./update-fleet.sh --dry-run   # preview what will change
./update-fleet.sh             # apply updates, sync prompts/extension/config, restart services
```

You can also re-run `./install.sh` — it compares the repo fingerprint against `~/.config/fleet-v2/install.sha256` and offers **`Update`**, **`Reinstall`**, or **`Quit untouched`**.

> **Note (GNOME Wayland):** After updating the top-bar extension, log out and log back in once so GNOME Shell reloads the ES module JavaScript.

---

## Commands & Services Reference

### CLI Commands & Scripts
| Command | Purpose |
|---|---|
| `fleet-ui --no-pill` | Launches the Orchestrator desktop tray daemon + GNOME top-bar bridge (`● Fleet-Control` & `● Node-Control`). |
| `node-setup` | Opens the standalone Worker Node widget (`Node-Control` top-left). |
| `./install.sh` | First-time setup / fingerprint-checked update (`--orchestrator`, `--node`, `--both`). |
| `./update-fleet.sh` | One-command Linux updater for existing installs (`--dry-run` supported). |
| `./pair-key.sh` | Generates/distributes the shared `0600` bearer token across orchestrator and worker nodes. |
| `./sync-ollama-models.sh` | Declarative Ollama model manager (`--dry-run`, `--prune`, `--add`, `--remove`). |
| `./uninstall.sh` | Clean removal (`--purge`, `--system`, `--all`; keeps Ollama & downloaded models). |
| `orchestrator/install-gnome-extension.sh` | Reinstalls the `fleet-control@opencode-fleet` GNOME Shell extension. |

### OpenCode Modes & Slash Commands
| Mode / Command | Purpose |
|---|---|
| `fleet-plan` | Plans tasks with roles, skills, `depends_on`, and checklist into `.fleet/plan.json` using whichever model is selected in OpenCode. |
| `fleet-assign` | Triggers `AssignChooserPopup` / `TaskAssignPopup` / `AnalyzeAssignPopup` to assign 1 endpoint per task/check. |
| `fleet-execute` | Runs only the selected assigned batch on your chosen endpoints and updates `.fleet/STATUS.md`. |
| `fleet-analyze` | Runs assigned checks and offers `Recheck` / `Fix Mistake` / `Redo Task` on failures. |
| `/fleet-status` | Opens the live-updated `.fleet/STATUS.md` report inside OpenCode. |

### Background Services & State Files
| Service / Path | Description |
|---|---|
| `fleet-node-agent.service` | User systemd unit exposing authenticated node telemetry & Ollama controls over ZeroTier (`node/node_agent.py`). |
| `~/.config/fleet-v2/task_history.jsonl` | Append-only log of task outcomes, timing, and failure rates per endpoint/model. |
| `~/.config/fleet-v2/task_history_summary.json` | Aggregated efficiency & failure summary used for recommendations. |
| `~/.config/fleet-v2/failed_responses/` | Raw failed LLM responses captured for debugging extraction/format errors. |
| `~/.cache/fleet-control.pending` | Cold-boot pending click queue so clicking `Fleet-Control` right after reboot opens on the first click. |
| `.fleet/plan.json` & `.fleet/STATUS.md` | Per-project plan, assignments, check results, and live status report. |

---

## Troubleshooting & Known Workarounds

### ZeroTier Issues
- **Node shows `OFF` or `NotAvailable`:**
  ```bash
  sudo zerotier-cli status
  sudo zerotier-cli listnetworks
  ping -c 2 <NODE_ZT_IP>
  ```
  Verify both laptops show `OK` and `ACCESS_DENIED` is not reported on the network.
- **Node is reachable by ping but returns `HTTP 401` / `403`:**
  - `401 Unauthorized`: Bearer token mismatch — re-run `./pair-key.sh` on both machines.
  - `403 Forbidden`: The node owner toggled **Orchestrator Engagement** off in `node-setup` (`DISABLED (LOCAL)`). Re-enable it on the worker node.
- **Firewall blocking node agent port:** Confirm the ZeroTier interface allows local subnet traffic, or re-run `./install.sh --node ...`.

### Ollama Issues
- **Node shows online, but no models appear / `Load` fails:**
  ```bash
  systemctl --user status fleet-node-agent.service
  systemctl --user restart fleet-node-agent.service
  curl -s http://<NODE_ZT_IP>:11434/api/tags | head -c 300
  ```
  If Ollama isn't running or bound to `0.0.0.0`, use **`Start`** in the node widget (which has an `ollama serve` fallback) or check `journalctl --user -u fleet-node-agent.service -n 40`.
- **Missing model on a worker node:** Run `./sync-ollama-models.sh --add <model-name>` or `./sync-ollama-models.sh --dry-run` to inspect drift.
- **Slow or stalled inference:** Click **`Probe`** in `Analysis` mode on the node card, check GPU/VRAM usage in `node-setup`, and unload idle models before loading a larger one.

### Online & Other Endpoint Issues (Known Workarounds)
- **NVIDIA `nemotron-3-ultra-550b-a55b` fails with `Function '...': Not found for account`:**
  - Known NVIDIA account/endpoint issue (even after rotating API keys).
  - **Workaround:** Switch the **`NVIDIA`** model dropdown in `Fleet-Control → 1. Open Config` to **`nvidia/nemotron-3.5-lightning-30b-a3b`** (verified working). Other working alternatives: `opencode/nemotron-3.5-lightning-free` or `opencode/nemotron-3.5-super-vl-free`.
- **NVIDIA `moonshotai/kimi-k3.1-pro` hangs with no reply:**
  - **Workaround:** Avoid `kimi-k3.1-pro`; use `nvidia/nemotron-3.5-lightning-30b-a3b` or route the task to `OpenAI GPT`, `Antigravity (agy-cli)`, or `DeepSeek DGX`.
- **Antigravity (`agy-cli`) probe or task times out / fails:**
  - Check auth and live quota directly:
    ```bash
    agy --version
    agy usage
    ```
  - Make sure you are signed in to Google AI Pro (`agy` interactive login) and haven't hit the 5h/weekly limit (the bridge automatically applies a 60s quota cooldown).
  - If `~/.gemini/config/mcp_config.json` is empty, write `{}` to it so JSON parsing succeeds.
  - Ensure you're running the latest `mcp_server/server.py` (handles `resources/list`, `prompts/list`, and unknown `-32601` MCP methods so `agy -p` doesn't stall during startup).
- **GNOME top-bar menu doesn't update or requires double-clicking after reboot:**
  - On **Wayland**, log out and log back in once after installing/updating `fleet-control@opencode-fleet`.
  - Ensure `fleet-ui --no-pill` is running; cold-start clicks are queued in `~/.cache/fleet-control.pending` and replayed on startup.
- **Live widget still shows old theme after `git pull`:**
  ```bash
  pkill -f "tray_app.py"; fleet-ui --no-pill &
  ```

---

## Tests

```bash
python3 -m unittest -v tests/test_fleet_v2.py
```

## Security Notes

- Never commit `config/fleet.json`, `config/masters.json`, `opencode.json`, `*.token`, or `*.key` (excluded in `.gitignore`).
- `node_agent.py` enforces bearer-token authentication (`hmac.compare_digest`) on ZeroTier endpoints and rejects remote control with `HTTP 403` when disabled by the node owner.
