---
name: coding-architecture
description: End-to-end MCP-deliverable Software Engineering, Architecture & Multi-Agent Workflow skill for OpenCode Fleet v2 — spec/architecture separation (CONSTITUTION.md + spec.md + Mermaid architecture.md), 1-file-per-worker parallelization, strict TDD & anti-rationalization gates, systematic debugging, differential security review, MCP/API builders, git worktree hygiene, and compound lesson memory.
---

# Coding, Architecture & Multi-Agent Workflow Skill (Fleet v2)

Use this skill for software features, backend/frontend apps, CLIs, MCP servers, refactors, document/artifact pipelines (`pdf`/`docx`/`xlsx`/`pptx`), and test suites.

Progressive-disclosure references (read on demand — keep task context ≤ 8 KB):
- `references/engineering_discipline.md` — `CONSTITUTION.md`/`spec.md` contract, anti-rationalization table, systematic debugging, evidence-based completion gate, compound closeout rule
- `references/coding_checklists.md` — differential security review & Semgrep/SARIF checklist, TDD/Playwright E2E, MCP builder handshake, git worktree & PR hygiene
- `scripts/verify_coding_compliance.py` — deterministic checker for docs, tests, oversized modules, hardcoded secrets, and risky code patterns

---

## Golden Rules (Spec-First + Disciplined Parallel Fleet Execution)
1. **Two-Layer Spec & Architecture Freeze Before Coding (`github/spec-kit` pattern):**
   - Freeze **`docs/spec.md`** (behavior, edge cases, non-goals; optional `reference/specs/CONSTITUTION.md` rules) separately from **`docs/architecture.md`** (Mermaid diagram, file map, exact public interfaces, error schema, security boundaries) before fanning out parallel workers.
2. **Strict 1-File-Per-Worker Parallelization (`GSD` atomic scoping):**
   - Split implementation (`src/module.py`) and tests (`tests/test_module.py`) into separate tasks so ZeroTier & cloud endpoints work in parallel without truncation or merge conflicts.
   - Keep `context_files` ≤ 8 KB per task; state exact interfaces concisely in `instruction`.
3. **Strict TDD, Anti-Rationalization & Evidence Gate (`obra/superpowers` + `addyosmani`):**
   - Every task MUST have a runnable behavioral `verify_cmd` (`unittest` / `pytest` / `npm test` / Playwright E2E / MCP stdio JSON-RPC).
   - Never accept `py_compile` alone, never skip tests for "small edits", and always verify real exit code (`RC=0`) + output before marking done (see `references/engineering_discipline.md`).
4. **Systematic Debugging Before Patching (`obra/superpowers`):**
   - On failure: **Reproduce → Isolate root cause → Minimal hypothesis fix → Regression test**. Never blindly retry or silence errors with broad `except`.
   - If the blocker is missing data, missing spec, or ambiguous instructions, raise **`===ISSUE===`** instead of burning retries.
5. **Structured Artifact & MCP Server Builders (`anthropics/skills`):**
   - New skills/plugins use `SKILL.md` + sibling `references/` and `scripts/` folders.
   - New MCP servers MUST pass a real stdio JSON-RPC `initialize` + `tools/list` + sample `tools/call` check.
   - Office/report artifacts (`pdf`, `docx`, `xlsx`, `pptx`) use reproducible scripts asserting non-empty, structurally valid output.
6. **Git Worktree & Compound Memory Hygiene (`EveryInc/compound-engineering`):**
   - Use isolated branches/worktrees for parallel features; never commit secrets, `.env`, or scratch files.
   - Preserve `.fleet/reports/<task_id>.max-retried-failed.{json,md}` and append solved root causes + avoidance rules to **`LESSONS_LEARNED.json`** after any retried/replanned task passes.

---

## Default 5-Phase MCP-Deliverable Software Template

### Phase 1 — Spec, Architecture & Security Scope *(1–2 tasks: `research` / `analyzer`)*
- Freeze `docs/spec.md` (behavior, acceptance criteria, non-goals) and `docs/architecture.md` (Mermaid diagram, file map, exact public interfaces, error handling, security boundaries).

### Phase 2 — Core Modules & Data Layer *(Parallel, 1 file per task: `coding`)*
- Fan out independent models, parsers, storage, and service modules simultaneously across enabled endpoints.
- Each task's `verify_cmd` imports and asserts core invariants (`unittest` / `pytest` / targeted assertions).

### Phase 3 — Integration, API / MCP / UI Layer *(Parallel where independent: `coding`)*
- Wire core modules into CLI, HTTP/MCP server, or frontend components; keep every file cohesive and well-typed.

### Phase 4 — Automated Tests & E2E Verification *(Parallel: `coding` + `analyzer`)*
- Unit & integration test suite (`unittest` / `pytest` / `vitest`).
- For web apps: **Playwright E2E** smoke/flow tests verifying real DOM rendering, forms, and API error states.

### Phase 5 — Differential Security Audit, Compliance Gate & Compound Closeout *(Sequential: `analyzer`)*
- Run `python3 <skill>/scripts/verify_coding_compliance.py . --json-out reports/coding_compliance.json`.
- Perform **differential security review** on `git diff` (auth, injection, path traversal, secrets, deserialization, timeouts — `references/coding_checklists.md`; optionally Semgrep/SARIF if installed).
- Run full test suite (verify exact `RC=0`), log solved pitfalls to `LESSONS_LEARNED.json`, and emit clean PR/release summary.
