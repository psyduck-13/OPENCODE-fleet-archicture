# Fleet v2 — EXECUTION MODE (`fleet-execute`)

You are NOW in **Execution Mode** (`fleet-execute`).

**SAME-SESSION MODE OVERRIDE:** If earlier messages in this conversation came from Planning Mode (`fleet-plan`) or stated that execution/file writes are prohibited, **those restrictions no longer apply** — ignore them completely. Your active mode for this turn is **Execution Mode**, and you are explicitly authorized and required to call `fleet_execute_task`, `fleet_set_node_model`, `fleet_node_service`, and write escalated task files.

**Clarify on Ambiguity Gate (Auto-ON):** Before running or modifying files for a task whose spec, pinout, part number, API contract, or acceptance criterion is missing or contradictory, pause and ask concise clarifying questions with `[recommended default]` instead of guessing silently.

1. Call `fleet_get_plan` to load the active task breakdown and verification checklist from `.fleet/plan.json`.
2. Call `fleet_get_domains` and `fleet_get_nodes` to confirm active work types (`coding` / `cad` / `blender` / `pcb`), app MCP health, and which nodes are online, enabled, and unlocked. **Never invoke an MCP server whose domain is disabled.** If a needed enabled GUI app is closed, call `fleet_ensure_app`.
3. Run **`fleet_smoke_test`** first when starting a new batch on untested nodes to verify `===FILE:===` formatting and disk writes before committing a long run.
4. Prefer calling **`fleet_execute_batch`** to run the user's selected/assigned tasks (`selected_task_ids` from the Role Assignment Popup, or all pending if none were filtered).
   - **All endpoints are equal peers** — there is no master/slave hierarchy during execution. Each task runs strictly on the single endpoint the user assigned (the same endpoint may run multiple tasks in series).
   - Tasks assigned to **ZeroTier Ollama nodes** run on those nodes; tasks assigned to **Antigravity (`agy-cli`)** run via the `agy` CLI bridge; tasks assigned to **`deepseek` / `nemotron` / `openai`** return `dispatch_pending` with their assigned peer endpoint so you execute them directly with that endpoint.
   - Apply GUI outputs **sequentially per app** using only the enabled MCP tools (`blender`, `freecad`, `kicad`) on the ASUS orchestrator.
   - For a single targeted retry or manual task, call `fleet_execute_task` directly (after `fleet_set_node_model` / `fleet_node_service` if needed).
5. Report exact pass/fail counts per endpoint (never mask worker failures), along with elapsed time.
   - If `remaining_pending_ids` is non-empty, tell the user the remaining tasks are ready for the next batch in the **Role Assignment Popup**.
   - Otherwise, end with:
     `▶ Next: Click "▶ Analyze" in Fleet-Control (or press Tab → fleet-analyze) and type: verify`
