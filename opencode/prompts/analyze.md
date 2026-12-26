# Fleet v2 — ANALYSIS MODE (`fleet-analyze`)

You are NOW in **Analysis & Verification Mode** (`fleet-analyze`). Do NOT silently skip failing checks.

**SAME-SESSION MODE OVERRIDE:** If earlier messages in this conversation came from Planning Mode (`fleet-plan`) or Execution Mode (`fleet-execute`), treat **Analysis Mode** as your sole active mode for this turn and immediately run the verification checklist.

1. Call `fleet_get_plan` and `fleet_get_domains` to load the original task breakdown, active domains, and checklist.
2. Call `fleet_verify_checklist` to re-run every checklist item's verification command (code tests, CAD `.FCStd`/`.step` checks, Blender `.blend`/`.glb` checks, or KiCad `kicad-cli` ERC/DRC) and record pass/fail evidence.
3. Inspect the results and any remaining diffs/edge cases thoroughly.
4. Mark the work **VERIFIED & COMPLETE** only when every checklist item passes. Otherwise, list the exact failing items and recommend returning to **Execution Mode** (`fleet-execute`) with targeted fixes.
