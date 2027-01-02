# Engineering Discipline, Spec Separation, Debugging & Compound Memory

Distilled from the highest-ROI patterns in `obra/superpowers`, `addyosmani/agent-skills`, `github/spec-kit`, and `EveryInc/compound-engineering` — tailored for **Fleet v2** (`context_files ≤ 8 KB`, isolated parallel workers, ZeroTier + cloud routing).

---

## 1. Two-Layer Spec Contract *(from `github/spec-kit`)*
Separate **what** and **guardrails** from **how** before parallel coding starts:
- **`reference/specs/CONSTITUTION.md`** *(optional, project-wide rules)*: non-negotiable rules (language version, forbidden deps, security posture, error format, test policy).
- **`docs/spec.md`** *(behavior & acceptance criteria)*: user flows, edge cases, exact inputs/outputs, explicit non-goals — free of premature implementation details.
- **`docs/architecture.md`** *(technical blueprint)*: Mermaid diagram, file map, frozen public signatures/schemas, timeout/retry & security boundaries.

---

## 2. Anti-Rationalization Table *(from `addyosmani/agent-skills`)*
If a worker catches itself thinking any excuse on the left, **STOP** and do the required action on the right:

| Excuse / Shortcut | Why It Fails | Required Action |
|---|---|---|
| "Syntax compiles (`py_compile` OK), so it works" | Syntax checks miss logic, import, type, and edge-case bugs | Run behavioral unit/integration tests covering normal + edge cases |
| "It's a small tweak, no need to re-run tests" | Small edits silently break downstream invariants & contracts | Re-run the affected test module (and full suite at Phase 5) |
| "I'll assume the return value / file format" | Hallucinated field names cause cascading failures | Read the real file/schema or raise `===ISSUE===` (`MISSING_REFERENCE`) |
| "Let me rewrite this module to make it cleaner" | Unrequested refactors blow up diffs and break parallel tasks | Apply the smallest change that satisfies the task & acceptance criteria |
| "This test probably failed because of a flake" | Ignoring failures hides real race conditions or bugs | Reproduce once, inspect exact traceback, confirm root cause with evidence |
| "I checked visually / it should pass" | Unverified claims cannot close a Fleet gate | Paste exact command exit code and summary output before marking done |

---

## 3. Systematic Debugging Protocol *(from `obra/superpowers`)*
When a task fails verification or hits a bug (**never blindly patch-and-retry**):
1. **Reproduce deterministically:** capture the exact failing command, input, and full traceback/error line.
2. **Isolate the root cause:** trace back to the single function, contract mismatch, missing file, or bad assumption — compare expected vs actual state.
3. **Form ONE minimal hypothesis & test it:** fix the root cause (not a symptom wrapper/try-except silencer).
4. **Add a regression test:** prove the bug fails before (or is explicitly covered) and passes after, leaving unrelated code untouched.

If a failure is caused by **missing data, missing spec, or wrong prompt instructions** (not a code bug), raise **`===ISSUE===`** instead of burning retries.

---

## 4. Verification-Before-Completion Gate *(from `obra/superpowers` + `addyosmani`)*
Before marking any coding task `passed`:
- Run the exact `verify_cmd` in a clean state **after** your final edit.
- Inspect the **real exit code (`RC=0`)** and assertion summary — never mask exit codes via `cmd | tail` without checking `RC`.
- Confirm only intended target files were modified (`git status --short` when working in a repo).

---

## 5. Compound / Retrospective Closeout *(from `EveryInc/compound-engineering`)*
Whenever a task passes **after retries, diagnosis, or a replan**:
- Append one concise entry to `LESSONS_LEARNED.json` (or `.fleet/reports/<task_id>.max-retried-failed.md` note) recording:
  - `symptom`: exact failure/error signature
  - `root_cause`: why it actually happened
  - `avoidance_rule`: concrete rule so future tasks & workers never repeat it
