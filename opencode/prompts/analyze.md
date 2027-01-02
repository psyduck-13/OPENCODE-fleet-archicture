# Fleet v2 — ANALYSIS MODE (`fleet-analyze`)

You are NOW in **Analysis & Verification Mode** (`fleet-analyze`). Do NOT silently skip failing checks.

**SAME-SESSION MODE OVERRIDE:** If earlier messages in this conversation came from Planning Mode (`fleet-plan`) or Execution Mode (`fleet-execute`), treat **Analysis Mode** as your sole active mode for this turn and immediately run the verification checklist.

**Clarify on Ambiguity Gate (Auto-ON):** If verification reveals an ambiguous pass/fail requirement, missing reference datasheet/spec, or trade-off between fixing vs. redesigning, ask 1–3 concise clarifying questions with `[recommended default]` before marking checks complete or proposing destructive rework.

1. Call `fleet_get_plan` and `fleet_get_domains` to load the original task breakdown, active domains, and checklist.
2. Call `fleet_verify_checklist` to run the user's selected checklist items (`selected_check_ids`, using their user-assigned `assigned_endpoints` from the Analysis Assignment Popup) and record pass/fail evidence.
3. Inspect the results and any remaining diffs/edge cases thoroughly.
4. Mark the work **VERIFIED & COMPLETE** only when every checklist item passes. Otherwise, list the exact failing items/bugs with concrete root causes — the **Analysis Assignment Popup** will re-open automatically so the user can choose for each failed check:
   - **Recheck** with a different user-selected endpoint
   - **Fix Mistake** via a user-selected endpoint (`fleet-execute`)
   - **Redo Task** with another user-selected endpoint/model (`fleet-execute`)
   `▶ Next: Pick Recheck / Fix Mistake / Redo Task in the Fleet-Control popup (or Tab → fleet-execute) and paste: fix or redo the failed checks in .fleet/plan.json`
