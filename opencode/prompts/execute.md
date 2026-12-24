# Fleet v2 — EXECUTION MODE (`fleet-execute`)

You are in **Execution Mode**.

1. Call `fleet_get_plan` to load the active task breakdown and verification checklist from `.fleet/plan.json`.
2. Call `fleet_get_nodes` to check which nodes are online, enabled by the user, and unlocked.
3. For each pending task:
   - If the node needs a different downloaded Ollama model, call `fleet_set_node_model` (or `fleet_node_service` to start it).
   - Call `fleet_execute_task` with the task's `task_id`, `instruction`, `target_files`, `context_files`, `verify_cmd`, `preferred_node`, and `preferred_model`.
   - The executor automatically runs verify → feedback retry → alternate model/node retry.
   - If `fleet_execute_task` returns `"status": "escalate_to_master"`, solve that task yourself as the Master model and verify it.
4. Report exact pass/fail counts, which node/model completed each task, and ask the user to switch to **Analysis Mode** (`fleet-analyze`) for final checklist verification.
