# Reusable `fleet-plan` Prompt Template — Any Software / Coding Project

> **How to use:**
> 1. Duplicate this template folder: `cp -r templates/coding-starter workspaces/<my-new-app>`
> 2. Drop specs, API schemas, mockups, or existing docs into `<my-new-app>/reference/specs/` and `reference/apis/`.
> 3. Replace every `[PLACEHOLDER]` below, switch OpenCode to **`fleet-plan`**, and paste.

---

```text
Workspace: /path/to/<my-new-app>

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
