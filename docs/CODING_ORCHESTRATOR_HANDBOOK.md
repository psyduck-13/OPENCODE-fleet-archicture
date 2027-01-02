# Fleet Orchestrator Coding & Software Design Handbook *(Any Project / Reusable Playbook)*

Use this handbook for **any** software project — backend APIs, CLI tools, full-stack web apps, MCP servers, data pipelines, refactors, or test suites — from an empty directory through frozen specs & architecture, parallel worker execution, TDD/E2E verification, security review, iterative revisions, and release.

Companion skill reference:
- [SKILL.md](file:///home/dum-e/LLM-Benchmark/opencode-fleet-architect/opencode/skills/coding-architecture/SKILL.md) — `coding-architecture` workflow
- [coding_checklists.md](file:///home/dum-e/LLM-Benchmark/opencode-fleet-architect/opencode/skills/coding-architecture/references/coding_checklists.md) — security, TDD/Playwright, MCP builder & release checklists

---

## 1. Create the Project Directory

Duplicate `templates/coding-starter/` or run:

```bash
mkdir -p <project-dir>/{.fleet,reference/specs,reference/apis,docs,src,tests,scripts,reports}
```

| Folder | Purpose |
|---|---|
| `reference/specs/` | Product requirements, wireframes, design docs, legacy behavior notes, or `CONSTITUTION.md` |
| `reference/apis/` | OpenAPI/Swagger specs, DB schemas, protobufs, third-party API docs |
| `docs/` | Generated `spec.md`, `architecture.md` (Mermaid diagram + frozen contracts), `security.md` |
| `src/` | Application / library source code (target **1 cohesive file per worker task**) |
| `tests/` | Unit, integration, and Playwright E2E tests |
| `scripts/` | Build, migration, codegen, smoke-test, or verification scripts |
| `reports/` | Test outputs, coverage, lint/typecheck, SARIF/Semgrep security scans, review notes |
| `.fleet/` | `plan.json`, `STATUS.md`, and immutable rollback snapshots in `.fleet/revisions/` |

---

## 2. Reference Inputs Checklist (Before Planning)

Collect real constraints inside `<project-dir>/reference/` before invoking `fleet-plan`:

| Category | What to Put in `reference/` |
|---|---|
| **Problem & Non-Goals** | User stories, acceptance criteria, hard constraints, explicit out-of-scope list |
| **Stack & Existing Repo Rules** | Language/runtime versions, package manager, lint/format rules, coding style (`CONSTITUTION.md` style rules) |
| **External APIs / Data Schemas** | OpenAPI YAML/JSON, SQL DDL, JSON Schema, sample payloads, error formats |
| **UI / UX Mockups** | Screenshots, Figma exports, route maps, accessibility requirements |
| **Security & Compliance** | Auth model, RBAC, secrets policy, rate limits, OWASP/data-retention requirements |
| **Existing Code / Baseline** | Repo path, key entrypoints, existing failing tests, or benchmark metrics |

> **Anti-context-rot rule:** Keep `context_files` ≤ 8 KB per worker task and freeze exact public interfaces in `docs/architecture.md` before fanning out parallel workers.

---

## 3. Recommended Fleet Resource Allocation

Use strong reasoning endpoints for architecture, specs, planning, security reviews, and replans; fan out 1-file-per-worker implementation and unit tests across fast local ZeroTier nodes and cloud coders.

| Task Role / Phase | Recommended Endpoint Type | Current Example (from live config) | Why |
|---|---|---|---|
| **Planning, Clarifying Qs, Spec/Architecture, Replan & Security Review** | Cloud reasoning (`openai` / `antigravity`) | `openai` (`gpt-6.2-astra`) / `antigravity` (`gemini-4-neon-medium`) | Strongest system design, edge-case spotting, adversarial review & `fleet_update_plan` deltas |
| **Repo Audit & Reference Doc Reading** | Agentic disk-read (`nemotron` / `openai`) | `nemotron` (`nvidia/nemotron-3-ultra-550b-a55b`) | Handles multi-file reading and contract extraction cleanly |
| **Core Modules, Data Models, CLI & Parsers (1 file/task)** | Fast local coders + cloud coder | `lenovo-i9` / `3` (`qwen2.5-coder:14b`), `asus-tuf` (`gpt-oss:20b`), `nemotron` | Maximum parallel throughput with zero merge conflicts |
| **API / MCP / UI Integration** | Strong coder | `nemotron` / `openai` / `asus-tuf` | Accurate typing, async/error paths, schema validation |
| **Unit Tests, Fixtures & Smoke Scripts** | Fast local coders | `3` (`echo_point`) / `lenovo-i9` | Fast deterministic TDD loops |
| **Playwright E2E / Full Suite / Differential Security Audit** | Strong analyzer | `openai` / `antigravity` / `nemotron` | Catches regressions, security bugs & missing edge cases |

---

## 4. Preflight Checklist

1. Open **Fleet-Control** (`Inspection & Setup` + `Graph View`).
2. Confirm:
   - **`coding: ON`** (turn `pcb` / `cad` / `blender` OFF unless this project also needs them)
   - **`Replan AI:`** pinned to `openai` or `antigravity`
   - Desired ZeroTier worker nodes show green **`IDLE`**
3. Confirm `opencode serve --service` is running.
4. Start a fresh OpenCode session (or reload `fleet-v2` MCP) so **`fleet_update_plan`** and **`fleet_plan_revisions`** are available.

---

## 5. Starting the Planning Phase (`fleet-plan`)

Switch OpenCode to **`fleet-plan`** and paste this reusable template (replace every `[PLACEHOLDER]`):

```text
Workspace: /path/to/<project-dir>

Goal: Build [PROJECT_SUMMARY — e.g. REST API / CLI tool / full-stack web app / MCP server / refactor].

Stack & Environment:
- Language / runtime / framework: [STACK — e.g. Python 3.11 + FastAPI / TypeScript + Next.js / Go]
- Test / lint / typecheck tools: [QUALITY_TOOLS — e.g. pytest + ruff + mypy / vitest + eslint + tsc + Playwright]
- Target deployment / packaging: [DEPLOY_TARGET — e.g. Docker / local CLI / systemd / Vercel]

Requirements:
1. Core user flows & acceptance criteria: [CORE_FLOWS]
2. Data model & external APIs / integrations: [DATA_AND_APIS]
3. Non-functional requirements (latency, scale, offline/error behavior, logging): [NFR]
4. Security requirements (auth, input validation, secrets handling, permissions): [SECURITY]
5. Reference files: read everything in reference/specs/ and reference/apis/ before freezing contracts.

Engineering rules (strict):
- Phase 1 MUST freeze docs/spec.md (behavior & acceptance criteria) and docs/architecture.md (Mermaid diagram, file map, exact public interfaces, error schema, security boundaries) before parallel coding begins.
- Strict 1-primary-file-per-worker-task fan-out so workers run in parallel without conflicts or truncation.
- Every task MUST include a runnable behavioral `verify_cmd` (unit test, integration test, stdio JSON-RPC call for MCP, or Playwright E2E for web UI) — NEVER accept syntax-only compile checks as done.
- Final phase MUST run full test suite, static/security scan (no hardcoded secrets, path traversal, SQL/shell injection), and differential code review.

Before finalizing the plan:
- Ask all necessary clarifying questions covering ambiguities in scope, API contracts, auth, database/storage, error states, UI behavior, and deployment.
- Assign execution strictly to enabled worker endpoints: [ALLOWED_EXECUTION_ENDPOINTS].
```

---

## 6. Execution, Monitoring & Verification Gates

1. Open **Pipeline Board** → select **`<project-dir> — plan.json`** in the session dropdown.
2. Adjust endpoint assignments per card (use **`P1/P2` priority spinbox** if two tasks share a node in series).
3. Click **`▶ Start`** (or switch OpenCode to **`fleet-execute`**).
4. Handle statuses accurately:
   - **`RUN #1/N` (cyan):** running on assigned worker.
   - **`VERIFIED` (green):** file written AND behavioral `verify_cmd` passed.
   - **`FIX #k/N` (purple/magenta):** test/verify failed; auto-retry running.
   - **`NEEDS INPUT` / `📌 ISS` (amber):** missing spec, credential, API schema, or design choice — answer in the **Issues** tab instead of blindly replanning.
   - **`MAX FAIL` / `FATAL` (red):** inspect **Report** & AI root-cause diagnosis (**systematic debugging: verify root cause before patching!**).
5. **Exit gates before shipping:**
   - Full unit + integration (+ Playwright E2E for UI) test suite green with real output logged
   - Lint / typecheck / build clean
   - Security scan (secrets, injection, traversal, auth checks) clean
   - Capture solved pitfalls in `LESSONS_LEARNED.json` / PR summary

---

## 7. Iterating Safely on Any Software Plan (Revisions, Diffs & Rollback)

Use **`fleet_update_plan`** for scope changes, refactors, or review feedback without wiping completed work:

| Operation | Behavior | Pipeline Board Visual |
|---|---|---|
| **`add`** | Adds new feature/test task + check | New card with **`ADDED`** badge |
| **`edit`** | Records before→after `change_diff`; resets **only** edited task to `redo`; soft-flags downstream `passed` tasks with `needs_review` | **`CHANGED (N)`** + **`REDO`**; `+`/`-`/`~` diff in Inspector; downstream **`REVIEW`** badge |
| **`discard`** | Marks task `discarded`, archives checks, excludes from active `X/Y` & phase gates | Muted **strikethrough** card (`DISCARDED`) |
| **`replace`** | Preserves old task as `superseded` (`replaced_by`), inserts replacement, rewires downstream `depends_on` | Old **`REPLACED`**, dashed **amber** arrow → **`NEW REPL`** |
| **`split`** | Preserves parent as `split` (`split_into`), inserts child subtasks, rewires downstream `depends_on` | Parent **`SPLIT`**, dashed **indigo** arrows → smaller **`SUBTASK`** boxes |

- `fleet_save_plan` defaults to **`mode="guard"`** (refuses silent wipes when progress exists).
- Every update/overwrite/replan/restore writes an immutable snapshot in **`.fleet/revisions/rev_XXXX.json`**.
- Use **`History: ON / OFF`** to toggle history cards and **`Rev:` → `↺ Restore`** for 1-click undo (auto-backs up current state first).
