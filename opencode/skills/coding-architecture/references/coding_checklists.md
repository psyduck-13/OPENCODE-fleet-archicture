# Coding, Security, MCP Builder & Release Checklists

## 1. Security & Differential Review Audit Gate *(incl. `trailofbits/skills` patterns)*
Run against the **actual diff** (`git diff`) as well as newly created files:
- [ ] **No hardcoded secrets:** zero API keys, bearer tokens, passwords, or private keys in source, fixtures, or tests.
- [ ] **Input & path safety:** validate relative paths against workspace root (block `..` traversal & symlink escapes), avoid `shell=True` with untrusted input, use parameterized SQL queries.
- [ ] **Safe parsing & deserialization:** no untrusted `eval()`, `exec()`, `pickle.loads()`, or `yaml.load()` without `SafeLoader`.
- [ ] **Auth & regression check (Differential Review):** verify every modified endpoint/handler preserves auth, tenant/permission checks, rate limits, and error sanitization (no leaked stack traces/tokens).
- [ ] **Atomic file writes:** write temp file + `os.replace()` for persistent JSON/state/config files so crashes never corrupt state.
- [ ] **Timeouts & cancellation:** every network call and subprocess has an explicit timeout and non-blocking cancellation path.
- [ ] **Optional static scanners (if installed):** run `semgrep --config auto --sarif` / `bandit -q -r src/` / `ruff check` and map any high-severity finding to a concrete fix before closeout.

## 2. TDD & Playwright E2E Verification
- **Strict Red-Green-Refactor (for new features & bug fixes):** write a failing behavioral test first (or confirm repro fails), implement minimal passing code, refactor cleanly, re-run.
- **Python:** `python3 -m py_compile <files> && python3 -m unittest -v tests/test_<mod>.py` (or `pytest -q`). Always verify real exit code (never pipe into `tail` without capturing `RC`).
- **Node/TS:** `npm run typecheck && npm test`.
- **Web UI (Playwright):** verify page loads with zero console errors, interactive controls update state, and error banners render cleanly on 4xx/5xx responses (`npx playwright test`).

## 3. MCP Server Builder Verification Gate
Every new MCP server MUST pass a real stdio JSON-RPC handshake test before finishing:
```bash
printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n' | python3 server.py
```
- Assert valid JSON-RPC responses on stdout, zero stray print logs on stdout (log only to stderr), and expected tool count/schemas.

## 4. Git Worktree, Compound Memory & Release / PR Hygiene
- Use isolated feature branches (`feat/<topic>`) or `git worktree add` when parallel agents edit overlapping subsystems.
- Before commit/push: run `git status --short` + `git diff --stat`, confirm zero scratch/secret files staged, run full test suite, and run `verify_coding_compliance.py .`.
- Record solved non-obvious pitfalls in `LESSONS_LEARNED.json` (`symptom`, `root_cause`, `avoidance_rule`) and summarize changes + exact verification commands in the PR description.
