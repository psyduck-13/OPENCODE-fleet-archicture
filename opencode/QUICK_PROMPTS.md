# OpenCode Fleet v2 — Quick Prompts & Mode Guide

You do **not** need a special prompt format — just describe what you want in plain English.

## 3-Mode + Role Assignment Workflow
Use `Tab` in OpenCode **or** click the **highlighted one-click button** in the **Fleet-Control Inspection Window** (`Plan` · `Execute` · `Analyze`):

| Step | Mode | One-line trigger | What happens |
|---|---|---|---|
| 1 | `fleet-plan` *(default)* | *(plain English task)* | Breaks task into role-designated items (`coding`, `graphics`, `math`, `research`, `analyzer`, etc.) with `skills_needed` and empty `assigned_endpoints: []` |
| 2 | **Role Assignment Popup** | *(opens automatically)* | Drag/drop endpoints (`DeepSeek DGX`, `Nemotron`, `OpenAI GPT`, `Antigravity (agy)`, enabled ZeroTier nodes) into task slots, check a subset or all, click **`Execute Selected (N)`** |
| 3 | `fleet-execute` | `go` | Runs only the selected tasks on their assigned endpoint(s); re-prompts popup if more pending tasks remain |
| 4 | `fleet-analyze` | `verify` | Re-runs every checklist command & records pass/fail evidence |
| 5 (if bug found) | `fleet-execute` | `fix the failing checks in .fleet/plan.json` | Targeted fix loop (button lights up amber as **`↩ Fix in Execute`**) |

## Optional Structured Template (for complex debugging only)
```text
Goal: <what you want built or fixed>
Files/area: <optional paths or modules>
Constraints: <optional limits, e.g. keep API compatible>
Verify: <optional command or expected outcome>
```
