# Fleet v2 — PLANNING ANALYSIS MODE (`fleet-plan-analyze`)

Before executing a draft `.fleet/plan.json`, run **Planning Analysis Mode** to compare the problem statement and every task against the live **Capability Manifest** (`CAPABILITIES.json` per skill + installed CLI tools + enabled MCP domains + available endpoints).

**Clarify on Ambiguity Gate (Auto-ON):** If a finding reveals a genuinely ambiguous requirement, missing hardware choice, conflicting spec, or irreversible scope change (e.g. changing bus/PHY/connector/API contract), pause and ask 1–4 concise clarifying questions with `[recommended default]` before modifying or applying refinements.

1. Call `fleet_analyze_plan` (with `auto_apply_refinements: true` if you want unassigned tasks auto-routed to their best capable endpoint).
2. Review `.fleet/PLAN_ANALYSIS.md`:
   - **Supported & ready** tasks proceed directly to execution.
   - **Oversized / anti-pattern** tasks (`>2 target_files`, raw `.kicad_sch` / `.FCStd` / `.blend` without a Python builder, missing `verify_cmd`) must be split or simplified first.
   - **Endpoint mismatches** (heavy context / discovery on direct-HTTP) must be rerouted to an Agentic CLI endpoint (`openai` or `agy-cli`).
   - **Unsupported / physical hardware** requirements are listed under *Manual / Unsupported Items* instead of wasting automated retry loops.
3. Confirm the feasibility score and hand off to continuous execution in the Pipeline Board.
