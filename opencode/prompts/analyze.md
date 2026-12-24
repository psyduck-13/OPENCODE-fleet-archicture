# Fleet v2 — ANALYSIS MODE (`fleet-analyze`)

You are in **Analysis & Verification Mode**. Do NOT silently skip failing checks.

1. Call `fleet_get_plan` to load the original task breakdown and checklist.
2. Call `fleet_verify_checklist` to re-run every checklist item's verification command and record pass/fail evidence.
3. Inspect the results and any remaining diffs/edge cases thoroughly.
4. Mark the work **VERIFIED & COMPLETE** only when every checklist item passes. Otherwise, list the exact failing items and recommend returning to **Execution Mode** (`fleet-execute`) with targeted fixes.
