# `local-fleet` OpenCode MCP Plugin (ZeroTier 4-Laptop Parallel Orchestrator)

Lets **OpenCode** (connected to **NVIDIA Nemotron**, **ChatGPT / OpenAI**, or any frontier cloud model) act as a **low-cost cloud governor** that delegates implementation, debugging, refactoring, testing, and scouting in **true parallel across your 4 local laptops over ZeroTier VPN**:

| Slot | Endpoint | Models | Best For |
|---|---|---|---|
| **ASUS** | `127.0.0.1:11434` (Ollama) | `gpt-oss:20b`, `gemma4:12b`, `devstral-small-2:24b` | Fast edits, debugging, scouting, specialist tasks |
| **Lenovo i7** | `10.206.180.162:8000` (Colibri Vulkan) | `qwen36-35b` | Heavy implementation, algorithms, refactoring |
| **Lenovo GPU 2** | `10.206.180.58:8000` (Colibri Vulkan) | `qwen36-35b` | Parallel heavy implementation & racing |
| **Lenovo i9** | `10.206.180.49:8000` (Colibri CPU) | `qwen36-35b` | Background tests, docs, parallel overflow |

## Quick Start

1. Start your local laptops via the floating status widget:
   ```bash
   llm-status
   ```
2. Launch OpenCode UI in any project directory:
   ```bash
   opencode
   ```
   Then press **`Tab`** inside the OpenCode UI to switch to the **`fleet-governor`** agent (and switch between NVIDIA Nemotron or ChatGPT/OpenAI anytime).

   For headless/CLI runs, `--agent` and `--model` belong on `opencode run`:
   ```bash
   opencode run --agent fleet-governor --model nvidia/nvidia/nemotron-3-ultra-550b-a55b "Your task here"
   opencode run --agent fleet-governor --model openai/gpt-6.2-sol "Your task here"
   ```

## Available MCP Tools Inside OpenCode

- `fleet_status` — Live health, ZeroTier VPN latency, loaded models, and parallel capacity across all 4 laptops.
- `fleet_local_scout` — Cheap local codebase summary using `gemma4:12b` / `qwen36-35b` so the cloud model does not burn tokens reading huge files.
- `fleet_dispatch_parallel` — Run N independent coding tasks simultaneously across all online laptops, each with an automated local `generate → verify → retry on different model` loop.
- `fleet_run_task` — Run a single governed coding/debugging/test task locally with verification and automatic local retries.
- `fleet_race_solve` — **Best-of-N racing** for hard bugs: dispatches the same tricky problem to up to 3–4 laptops in parallel, runs `verify_cmd`, and keeps the first passing fix.
- `fleet_apply_result` — Atomically apply staged files from a run after reviewing the compact diff.
- `fleet_control_node` — Start/stop a local laptop service (`asus`, `i7`, `i9`, `gpu2`) over verified SSH/systemctl.

## How It Saves Cloud API Cost

1. **Scout locally** (`fleet_local_scout`) instead of dumping large files into Nemotron/ChatGPT.
2. **Plan once in cloud**, then **execute in parallel locally** (`fleet_dispatch_parallel`).
3. **Retry locally** — verification failures automatically retry on a different local model up to `max_local_retries` times before ever calling back to the cloud governor.
4. **Compact diffs only** — the cloud governor receives only pass/fail status, compact unified diffs, and short failure tracebacks instead of full generated files.
