---
description: Open or refresh the live Fleet Status Report (.fleet/STATUS.md) showing plan, task tags, retries, and analysis results
---

Call the `fleet_status_report` MCP tool for the current workspace.
1. Print the absolute path to `.fleet/STATUS.md` so the user can open it in a separate tab/editor and watch live updates as work runs.
2. Print a compact live summary showing counts for: `ONGOING`, `CORRECTLY COMPLETED`, `PARTIALLY COMPLETED (HAS BUGS)`, `VERIFIED`, `VALIDATION FAILED`, `RETRY`, and `BUG FIX` (with number of tries).
3. If the user asks to open it in a separate tab/editor, show or run `code .fleet/STATUS.md` or `xdg-open .fleet/STATUS.md` (if available).
