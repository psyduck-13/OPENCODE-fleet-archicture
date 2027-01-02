"""Structured per-task verification reports & complexity-proportional retry policy.

Writes atomic JSON reports to `.fleet/reports/<task_id>.json` so failed checks
produce actionable, specific bug lists instead of raw `exit 1:` stderr.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

# User-confirmed default retry budgets by complexity level
DEFAULT_RETRY_BUDGETS: dict[str, int] = {
    "low": 5,
    "simple": 5,
    "medium": 10,
    "moderate": 10,
    "high": 20,
    "complex": 20,
}


def default_retry_budget(complexity: str = "medium") -> int:
    key = str(complexity or "medium").strip().lower()
    return DEFAULT_RETRY_BUDGETS.get(key, 10)


def report_path(workspace_dir: str | Path, task_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("_") or "task"
    return Path(workspace_dir).resolve() / ".fleet" / "reports" / f"{safe_id}.json"


def _extract_location(line: str) -> str:
    m = re.search(r'File "([^"]+)", line (\d+)', line)
    if m:
        return f"{Path(m.group(1)).name}:{m.group(2)}"
    m2 = re.search(r'([A-Za-z0-9_./-]+\.(?:py|js|ts|tsx|jsx|rs|go|c|h|md|json|yaml|toml|csv|kicad_sch|kicad_pcb|kicad_pro|kicad_sym|kicad_mod|net)):(\d+)', line)
    if m2:
        return f"{m2.group(1)}:{m2.group(2)}"
    return ""


def parse_verification_bugs(
    raw_output: str,
    task_id: str,
    verify_cmd: str = "",
    passed: bool = False,
    previous_bug_count: int | None = None,
    bug_history: list[int] | None = None,
) -> dict[str, Any]:
    """Convert verification command/reviewer output into a structured bug report."""
    text = str(raw_output or "").strip()
    history = list(bug_history or [])

    if passed:
        return {
            "task_id": str(task_id),
            "status": "passed",
            "verify_cmd": verify_cmd,
            "summary": "Verification passed cleanly with 0 bugs.",
            "bugs": [],
            "bug_count": 0,
            "previous_bug_count": previous_bug_count,
            "delta": (0 - previous_bug_count) if isinstance(previous_bug_count, int) else 0,
            "recommended_action": "pass",
            "updated_at": time.time(),
        }

    bugs: list[dict[str, str]] = []
    seen: set[str] = set()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    err_patterns = (
        "error",
        "assert",
        "exception",
        "failed",
        "missing",
        "not found",
        "no such file",
        "traceback",
        "syntax",
        "importerror",
        "modulenotfound",
        "typeerror",
        "valueerror",
        "keyerror",
        "attributeerror",
        "nameerror",
        "cannot open",
        "cannot load",
        "violation",
        "unconnected",
        "unresolved",
        "mismatch",
        "orphan",
        "shorted",
        "floating",
        "invalid",
        "conflict",
        "duplicate",
        "timed out",
        "timeout",
        "panic:",
        "oom",
        "sigkill",
        "killed",
        "permission denied",
    )

    last_loc = ""
    for ln in lines:
        loc = _extract_location(ln)
        if loc:
            last_loc = loc
        low = ln.lower()
        # Skip benign summary lines like "0 errors, 0 failed" or passing test names containing "missing"
        if re.search(r"\b0\s+(?:errors?|failures?|failed|violations?)\b", low) or re.search(r"\.\.\.\s*ok$", low):
            continue
        if any(tok in low for tok in err_patterns):
            key = low[:120]
            if key in seen:
                continue
            seen.add(key)
            sev = "high" if any(k in low for k in ("syntax", "importerror", "modulenotfound", "no such file", "cannot open")) else "medium"
            expected = "Check passes cleanly with exit code 0"
            fix_hint = f"Fix the reported issue: {ln[:180]}"
            if "no such file" in low or "cannot open" in low or "does not exist" in low:
                expected = "Required target file exists and is readable"
                fix_hint = f"Create or restore the missing file referenced here: {ln[:160]}"
            elif "assert" in low:
                expected = "Assertion evaluates to True"
                fix_hint = f"Review logic/return values failing assertion: {ln[:160]}"
            elif "modulenotfound" in low or "importerror" in low:
                expected = "Module/symbol imports cleanly"
                fix_hint = f"Ensure required module/function exists and import name matches: {ln[:160]}"
            bugs.append({
                "id": f"{task_id}-b{len(bugs) + 1}",
                "severity": sev,
                "location": last_loc or "(check output)",
                "expected": expected,
                "actual": ln[:220],
                "fix_instruction": fix_hint,
            })
            if len(bugs) >= 20:
                break

    if not bugs:
        fallback = lines[-1][:220] if lines else "Command exited non-zero without diagnostic output."
        bugs.append({
            "id": f"{task_id}-b1",
            "severity": "medium",
            "location": last_loc or "(check output)",
            "expected": "Verification command exits with status 0",
            "actual": fallback,
            "fix_instruction": f"Re-check task requirements and verify command output: {fallback}",
        })

    bug_count = len(bugs)
    delta = (bug_count - previous_bug_count) if isinstance(previous_bug_count, int) else 0
    new_history = history + [bug_count]
    rec = "redo" if should_trigger_redo(new_history) else "fix"
    summary = (
        f"{bug_count} bug(s) found"
        + (f" (delta {delta:+d} vs prior run)" if isinstance(previous_bug_count, int) else "")
        + (f" — stagnating, recommend REDO." if rec == "redo" else " — targeted FIX recommended.")
    )
    return {
        "task_id": str(task_id),
        "status": "failed",
        "verify_cmd": verify_cmd,
        "summary": summary,
        "bugs": bugs,
        "bug_count": bug_count,
        "previous_bug_count": previous_bug_count,
        "delta": delta,
        "recommended_action": rec,
        "raw_tail": text[-800:],
        "updated_at": time.time(),
    }


def should_trigger_redo(bug_history: list[int], window: int = 2) -> bool:
    """Return True if bug count has failed to decrease for `window` consecutive retries."""
    if len(bug_history) < window + 1:
        return False
    recent = bug_history[-(window + 1):]
    return all(recent[i + 1] >= recent[i] for i in range(window))


def write_verify_report(workspace_dir: str | Path, task_id: str, report: dict[str, Any]) -> Path:
    out = report_path(workspace_dir, task_id)
    _atomic_dump_json(out, report)
    return out


def load_verify_report(workspace_dir: str | Path, task_id: str) -> dict[str, Any]:
    p = report_path(workspace_dir, task_id)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def format_bugs_for_prompt(report: dict[str, Any], max_bugs: int = 12) -> str:
    """Format structured bugs as precise, actionable instructions for a retry worker."""
    bugs = list(report.get("bugs") or [])[:max_bugs]
    if not bugs:
        return str(report.get("summary") or "")
    lines = [f"VERIFICATION BUG REPORT ({report.get('bug_count', len(bugs))} bug(s) to fix):"]
    for b in bugs:
        loc = f" [{b.get('location')}]" if b.get("location") else ""
        lines.append(
            f"- {b.get('id', 'bug')} ({b.get('severity', 'medium')}){loc}: {b.get('actual', '')}\n"
            f"  FIX: {b.get('fix_instruction', '')}"
        )
    return "\n".join(lines)


def scrap_report_path(workspace_dir: str | Path, task_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("_") or "task"
    return Path(workspace_dir).resolve() / ".fleet" / "reports" / f"{safe_id}.max-retried-failed.json"


def scrap_report_md_path(workspace_dir: str | Path, task_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("_") or "task"
    return Path(workspace_dir).resolve() / ".fleet" / "reports" / f"{safe_id}.max-retried-failed.md"


def stream_subprocess_lines(
    proc: Any,
    *,
    timeout_s: float = 180.0,
    idle_timeout_s: float | None = None,
    abort_evt: Any = None,
    on_line: Any = None,
) -> tuple[list[str], bool, bool]:
    """Read `proc.stdout` line-by-line WITHOUT ever blocking past 0.25s, so both
    `abort_evt`, `timeout_s`, and optional `idle_timeout_s` fire immediately even
    when a CLI hangs silently.

    Returns `(lines, was_aborted, timed_out)`.
    """
    import select as _select

    lines: list[str] = []
    t0 = time.monotonic()
    last_activity = t0
    stdout = proc.stdout
    if stdout is None:
        return lines, False, False
    fd = stdout.fileno()
    os.set_blocking(fd, False)
    buf = ""
    was_aborted = False
    timed_out = False

    def _kill_proc() -> None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    while True:
        now = time.monotonic()
        if abort_evt is not None and abort_evt.is_set():
            was_aborted = True
            _kill_proc()
            break
        if now - t0 > timeout_s:
            timed_out = True
            _kill_proc()
            break
        if idle_timeout_s is not None and (now - last_activity) > idle_timeout_s:
            timed_out = True
            _kill_proc()
            break
        try:
            rlist, _, _ = _select.select([fd], [], [], 0.25)
        except Exception:
            rlist = []
        if rlist:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                chunk = b""
            except OSError:
                chunk = b""
            if not chunk:
                break
            last_activity = time.monotonic()
            buf += chunk.decode("utf-8", errors="replace")
            while "\n" in buf:
                ln, buf = buf.split("\n", 1)
                ln_full = ln + "\n"
                lines.append(ln_full)
                if on_line is not None:
                    on_line(ln_full)
        elif proc.poll() is not None:
            # Drain any remaining buffered bytes after process exit
            try:
                rem = os.read(fd, 65536)
                if rem:
                    buf += rem.decode("utf-8", errors="replace")
            except Exception:
                pass
            break
    if buf:
        lines.append(buf)
        if on_line is not None:
            on_line(buf)
    return lines, was_aborted, timed_out


def lessons_learned_path(workspace_dir: str | Path) -> Path:
    return Path(workspace_dir).resolve() / ".fleet" / "reports" / "LESSONS_LEARNED.json"


def thinking_log_path(workspace_dir: str | Path, task_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("_") or "task"
    return Path(workspace_dir).resolve() / ".fleet" / "thinking" / f"{safe_id}.log"


def clear_thinking_log(workspace_dir: str | Path, task_id: str, header: str = "") -> Path:
    p = thinking_log_path(workspace_dir, task_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text((header.rstrip() + "\n") if header else "", encoding="utf-8")
    return p


def append_thinking(workspace_dir: str | Path, task_id: str, text: str) -> None:
    if not text:
        return
    p = thinking_log_path(workspace_dir, task_id)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:
        pass


def read_thinking_log(workspace_dir: str | Path, task_id: str, tail_chars: int = 24000) -> str:
    p = thinking_log_path(workspace_dir, task_id)
    if not p.is_file():
        return ""
    try:
        size = p.stat().st_size
        max_bytes = max(4096, tail_chars * 4)
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read()
        txt = data.decode("utf-8", errors="replace")
        return txt[-tail_chars:] if len(txt) > tail_chars else txt
    except Exception:
        return ""


def abort_report_path(workspace_dir: str | Path, task_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("_") or "task"
    return Path(workspace_dir).resolve() / ".fleet" / "reports" / f"{safe_id}.aborted.json"


def abort_report_md_path(workspace_dir: str | Path, task_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("_") or "task"
    return Path(workspace_dir).resolve() / ".fleet" / "reports" / f"{safe_id}.aborted.md"


def load_abort_report(workspace_dir: str | Path, task_id: str) -> dict[str, Any]:
    p = abort_report_path(workspace_dir, task_id)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_abort_report(
    workspace_dir: str | Path,
    task_id: str,
    *,
    endpoint: str,
    model: str = "",
    attempts: int = 0,
    retry_budget: int = 0,
    handoff_summary: str = "",
    target_files: list[str] | None = None,
    thinking_tail: str = "",
    last_error: str = "",
    task_title: str = "",
) -> dict[str, Any]:
    """Write `.fleet/reports/<task_id>.aborted.{json,md}` capturing graceful partial progress."""
    ws = Path(workspace_dir).resolve()
    files_present: list[dict[str, Any]] = []
    for rel in (target_files or []):
        fp = ws / rel
        if fp.is_file():
            try:
                files_present.append({"path": rel, "bytes": fp.stat().st_size})
            except OSError:
                pass
    out_json = abort_report_path(ws, task_id)
    out_md = abort_report_md_path(ws, task_id)
    payload: dict[str, Any] = {
        "task_id": str(task_id),
        "task_title": str(task_title or ""),
        "status": "aborted",
        "endpoint": str(endpoint or ""),
        "model": str(model or ""),
        "attempts": int(attempts or 0),
        "retry_budget": int(retry_budget or 0),
        "handoff_summary": str(handoff_summary or "").strip(),
        "files_present": files_present,
        "thinking_tail": str(thinking_tail or "")[-4000:],
        "last_error": str(last_error or "")[:500],
        "json_path": str(out_json),
        "md_path": str(out_md),
        "timestamp": time.time(),
    }
    _atomic_dump_json(out_json, payload)
    ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(payload["timestamp"]))
    md_lines = [
        f"# Graceful Abort Handoff Report — `{task_id}`" + (f" ({payload['task_title']})" if payload["task_title"] else ""),
        "",
        f"- **Aborted At:** {ts_str}",
        f"- **Endpoint / Model:** `{endpoint}` / `{model or 'default'}`",
        f"- **Progress Before Abort:** Attempt {attempts}/{retry_budget}",
        "",
        "## Endpoint Handoff Summary (Work Done Till Abort)",
        payload["handoff_summary"] or "_No additional summary returned by endpoint; partial workspace state preserved below._",
        "",
        "## Target Files Present on Disk",
    ]
    if files_present:
        for f in files_present:
            md_lines.append(f"- `{f['path']}` ({f['bytes']} bytes)")
    else:
        md_lines.append("- _(no target files written yet)_")
    if payload["last_error"]:
        md_lines.extend(["", "## Last Verification / Error Note", payload["last_error"]])
    if payload["thinking_tail"]:
        md_lines.extend(["", "## Last Thinking Trace", "```", payload["thinking_tail"][-2000:], "```"])
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return payload


def _atomic_dump_json(path: Path, data: Any) -> Path:
    from orchestrator.state import atomic_write_json
    atomic_write_json(path, data)
    return path


def load_scrap_report(workspace_dir: str | Path, task_id: str) -> dict[str, Any]:
    """Load accumulated max-retried-failed post-mortem memory for a task."""
    p = scrap_report_path(workspace_dir, task_id)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_workspace_lessons(
    workspace_dir: str | Path,
    exclude_task_id: str = "",
    max_items: int = 5,
    role: str = "",
) -> list[dict[str, Any]]:
    """Load workspace-wide remembered mistakes from other scrapped tasks.

    When `role` is given, only lessons from tasks with the same role are returned
    (lessons recorded without a role still apply) so e.g. coding tasks never
    receive irrelevant PCB pitfalls.
    """
    p = lessons_learned_path(workspace_dir)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        lessons = list(data.get("lessons") or []) if isinstance(data, dict) else []
    except Exception:
        return []
    ex = str(exclude_task_id or "").strip()
    want_role = str(role or "").strip().lower()
    filtered = [
        x for x in lessons
        if str(x.get("task_id") or "") != ex
        and (not want_role or not x.get("role") or str(x.get("role")).lower() == want_role)
    ]
    filtered.sort(key=lambda x: (-int(x.get("count", 1)), -float(x.get("updated_at", 0.0))))
    return filtered[:max_items]


def write_scrap_report(
    workspace_dir: str | Path,
    task_id: str,
    *,
    reason: str,
    endpoint: str,
    model: str = "",
    attempts: int = 0,
    retry_budget: int = 0,
    bug_history: list[int] | None = None,
    attempt_reports: list[dict[str, Any]] | None = None,
    task_title: str = "",
    role: str = "",
) -> dict[str, Any]:
    """Generate/append `.fleet/reports/<task_id>.max-retried-failed.{json,md}` and
    update workspace `.fleet/reports/LESSONS_LEARNED.json` so redos never repeat
    scrapped mistakes or hallucination loops.
    """
    from orchestrator.state import file_lock
    ll_path = lessons_learned_path(workspace_dir)
    with file_lock(ll_path):
        return _write_scrap_report_locked(
            workspace_dir,
            task_id,
            reason=reason,
            endpoint=endpoint,
            model=model,
            attempts=attempts,
            retry_budget=retry_budget,
            bug_history=bug_history,
            attempt_reports=attempt_reports,
            task_title=task_title,
            role=role,
        )


def _write_scrap_report_locked(
    workspace_dir: str | Path,
    task_id: str,
    *,
    reason: str,
    endpoint: str,
    model: str = "",
    attempts: int = 0,
    retry_budget: int = 0,
    bug_history: list[int] | None = None,
    attempt_reports: list[dict[str, Any]] | None = None,
    task_title: str = "",
    role: str = "",
) -> dict[str, Any]:
    existing = load_scrap_report(workspace_dir, task_id)
    runs: list[dict[str, Any]] = list(existing.get("runs") or [])

    # Collect & deduplicate mistakes across this scrapped run
    run_mistakes: dict[str, dict[str, Any]] = {}
    for rep in (attempt_reports or []):
        for b in (rep.get("bugs") or []):
            actual = str(b.get("actual") or "").strip()
            if not actual:
                continue
            key = re.sub(r"\s+", " ", actual.lower())[:120]
            if key not in run_mistakes:
                run_mistakes[key] = {
                    "key": key,
                    "severity": str(b.get("severity") or "medium"),
                    "location": str(b.get("location") or ""),
                    "actual": actual[:220],
                    "avoidance_rule": str(b.get("fix_instruction") or f"Do not repeat: {actual[:160]}")[:220],
                    "count": 0,
                }
            run_mistakes[key]["count"] += 1

    if not run_mistakes:
        fallback_msg = str(reason or "Task hit max retries / stagnation without passing verification.")
        key = fallback_msg.lower()[:120]
        run_mistakes[key] = {
            "key": key,
            "severity": "high",
            "location": "(scrap summary)",
            "actual": fallback_msg[:220],
            "avoidance_rule": "Abandon prior failed approach; re-read requirements & verify outputs step by step.",
            "count": max(1, int(attempts or 1)),
        }

    sorted_run_mistakes = sorted(run_mistakes.values(), key=lambda m: (-m["count"], m["actual"]))
    comparison_with_prev: dict[str, list[str]] = {}
    if runs:
        prev_run = runs[-1]
        prev_by_key = {
            str(m.get("key") or str(m.get("actual") or "").lower()[:120]): str(m.get("actual") or "")
            for m in (prev_run.get("mistakes") or [])
        }
        cur_by_key = {m["key"]: m["actual"] for m in sorted_run_mistakes}
        comparison_with_prev = {
            "resolved_from_prev": [txt for k, txt in prev_by_key.items() if k not in cur_by_key],
            "persisted_from_prev": [txt for k, txt in cur_by_key.items() if k in prev_by_key],
            "new_in_this_run": [txt for k, txt in cur_by_key.items() if k not in prev_by_key],
        }

    run_entry = {
        "scrap_run": len(runs) + 1,
        "timestamp": time.time(),
        "reason": str(reason or "max_retries_exhausted"),
        "endpoint": str(endpoint or ""),
        "model": str(model or ""),
        "attempts": int(attempts or 0),
        "retry_budget": int(retry_budget or 0),
        "bug_history": list(bug_history or []),
        "mistakes": sorted_run_mistakes,
        "comparison_with_prev": comparison_with_prev,
    }
    runs.append(run_entry)

    # Aggregate cumulative mistakes across ALL scrap runs for this task
    agg: dict[str, dict[str, Any]] = {}
    endpoints_tried: list[str] = []
    for r in runs[-50:]:
        ep_lbl = f"{r.get('endpoint', '')}" + (f" ({r.get('model')})" if r.get("model") else "")
        if ep_lbl.strip() and ep_lbl not in endpoints_tried:
            endpoints_tried.append(ep_lbl)
        for m in (r.get("mistakes") or []):
            k = str(m.get("key") or str(m.get("actual") or "").lower()[:120])
            if k not in agg:
                agg[k] = {
                    "key": k,
                    "severity": str(m.get("severity") or "medium"),
                    "location": str(m.get("location") or ""),
                    "actual": str(m.get("actual") or ""),
                    "avoidance_rule": str(m.get("avoidance_rule") or ""),
                    "count": 0,
                }
            agg[k]["count"] += int(m.get("count") or 1)

    ranked_mistakes = sorted(
        agg.values(),
        key=lambda x: (0 if x["severity"] == "high" else 1, -int(x["count"]), x["actual"]),
    )
    do_not_repeat = [
        f"AVOID [{m['location'] or 'general'}] (failed ×{m['count']}): {m['actual']} -> {m['avoidance_rule']}"
        for m in ranked_mistakes[:12]
    ]

    out_json = scrap_report_path(workspace_dir, task_id)
    out_md = scrap_report_md_path(workspace_dir, task_id)
    payload: dict[str, Any] = {
        "task_id": str(task_id),
        "task_title": str(task_title or existing.get("task_title") or ""),
        "status": "max_retried_failed",
        "scrap_count": len(runs),
        "latest_reason": run_entry["reason"],
        "endpoints_tried": endpoints_tried,
        "repeated_mistakes": ranked_mistakes[:25],
        "do_not_repeat": do_not_repeat,
        "runs": runs[-50:],
        "json_path": str(out_json),
        "md_path": str(out_md),
        "updated_at": time.time(),
    }
    _atomic_dump_json(out_json, payload)

    # Also write human-readable markdown post-mortem report preserving ALL prior scrap runs + deltas
    md_lines = [
        f"# Max-Retried-Failed Post-Mortem — `{task_id}`" + (f" ({payload['task_title']})" if payload["task_title"] else ""),
        "",
        f"- **Total Max-Retry Failures (Scrap Runs):** {payload['scrap_count']}",
        f"- **Latest Reason:** {payload['latest_reason']}",
        f"- **Failed Workers Tried:** {', '.join(endpoints_tried) or '—'}",
        "",
        "## Cumulative Recurring Mistakes (DO NOT REPEAT on Redo)",
    ]
    for idx, m in enumerate(ranked_mistakes[:20], 1):
        loc = f" `{m['location']}`" if m.get("location") else ""
        md_lines.append(f"{idx}. **[{m['severity'].upper()} ×{m['count']}]**{loc}: {m['actual']}")
        md_lines.append(f"   - **Guardrail:** {m['avoidance_rule']}")
    md_lines.append("")
    md_lines.append("## Run-by-Run Max-Retry Failure History")
    for r in runs[-50:]:
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(r.get("timestamp") or 0)))
        md_lines.append(
            f"### Scrap #{r['scrap_run']} — `{r['endpoint']}` / `{r['model'] or 'default'}` ({ts_str})"
        )
        md_lines.append(
            f"- **Tries:** {r['attempts']}/{r['retry_budget']} · **Bug trend:** `{r['bug_history']}` · **Reason:** {r['reason']}"
        )
        cmp_d = r.get("comparison_with_prev") or {}
        if cmp_d:
            if cmp_d.get("resolved_from_prev"):
                md_lines.append(f"- **Resolved vs Previous Scrap:** {len(cmp_d['resolved_from_prev'])} mistake(s) fixed")
                for txt in cmp_d["resolved_from_prev"][:5]:
                    md_lines.append(f"  - ✓ {txt}")
            if cmp_d.get("persisted_from_prev"):
                md_lines.append(f"- **Persisted (Still Looping):** {len(cmp_d['persisted_from_prev'])} mistake(s)")
                for txt in cmp_d["persisted_from_prev"][:5]:
                    md_lines.append(f"  - ⚠ {txt}")
            if cmp_d.get("new_in_this_run"):
                md_lines.append(f"- **New Mistakes in Scrap #{r['scrap_run']}:** {len(cmp_d['new_in_this_run'])}")
                for txt in cmp_d["new_in_this_run"][:5]:
                    md_lines.append(f"  - + {txt}")
        for m in (r.get("mistakes") or [])[:10]:
            loc = f" `{m.get('location')}`" if m.get("location") else ""
            md_lines.append(f"- [{str(m.get('severity', 'med')).upper()} ×{m.get('count', 1)}]{loc}: {m.get('actual', '')}")
        md_lines.append("")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    # Persist top lessons into workspace-wide LESSONS_LEARNED.json
    ll_path = lessons_learned_path(workspace_dir)
    ll_data: dict[str, Any] = {"lessons": []}
    if ll_path.is_file():
        try:
            loaded = json.loads(ll_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                ll_data = loaded
        except Exception:
            pass
    by_lesson: dict[str, dict[str, Any]] = {
        f"{x.get('task_id')}::{x.get('key')}": x for x in (ll_data.get("lessons") or []) if isinstance(x, dict)
    }
    now_ts = time.time()
    _INFRA_NOISE = ("invalid model selection", "timed out", "timeouterror", "required mcp server disabled", "connection refused", "aborted by user")
    for m in ranked_mistakes[:6]:
        if any(tok in str(m.get("actual") or "").lower() for tok in _INFRA_NOISE):
            continue
        lk = f"{task_id}::{m['key']}"
        by_lesson[lk] = {
            "task_id": str(task_id),
            "role": str(role or "").lower(),
            "key": m["key"],
            "severity": m["severity"],
            "location": m["location"],
            "actual": m["actual"],
            "avoidance_rule": m["avoidance_rule"],
            "count": int(m["count"]),
            "updated_at": now_ts,
        }
    all_lessons = sorted(by_lesson.values(), key=lambda x: -float(x.get("updated_at", 0.0)))[:50]
    _atomic_dump_json(ll_path, {"updated_at": now_ts, "lessons": all_lessons})
    return payload


def format_scrap_memory_for_prompt(
    scrap_report: dict[str, Any],
    workspace_lessons: list[dict[str, Any]] | None = None,
    max_mistakes: int = 10,
) -> str:
    """Format remembered scrapped-attempt mistakes into a strict anti-hallucination prompt block."""
    parts: list[str] = []
    if scrap_report and (scrap_report.get("repeated_mistakes") or scrap_report.get("do_not_repeat")):
        # Filter out transient infra/variant/timeout noise so code/engineering redos stay razor-focused
        raw_mistakes = list(scrap_report.get("repeated_mistakes") or [])
        filtered_mistakes = [m for m in raw_mistakes if not is_infra_delivery_error(str(m.get("actual") or ""))]
        if not filtered_mistakes:
            filtered_mistakes = raw_mistakes
        sc = int(scrap_report.get("scrap_count") or 1)
        eps = ", ".join(scrap_report.get("endpoints_tried") or []) or "prior worker"
        parts.append(
            f"=== PREVIOUS SCRAPPED ATTEMPT(S) ({sc}× max-retried-failed) — MISTAKES YOU MUST NOT REPEAT ==="
        )
        parts.append(f"Prior scrapped worker(s): {eps}")
        parts.append(f"Why prior attempt was scrapped: {scrap_report.get('latest_reason', 'exhausted retries / stagnated')}")
        parts.append("RECURRING MISTAKES THAT CAUSED SCRAP (ESCAPE THE LOOP — DO NOT REPEAT THESE):")
        for idx, m in enumerate(filtered_mistakes[:max_mistakes], 1):
            loc = f" [{m.get('location')}]" if m.get("location") else ""
            parts.append(
                f"{idx}. [{str(m.get('severity', 'med')).upper()} ×{m.get('count', 1)}]{loc}: {m.get('actual', '')}\n"
                f"   DO NOT REPEAT -> {m.get('avoidance_rule', '')}"
            )
        parts.append(
            "MANDATE: Start with a clean, verified design that explicitly avoids EVERY mistake above. "
            "Do NOT reuse broken assumptions, missing symbols, or fabricated files from the scrapped run."
        )
        parts.append("=== END TASK SCRAP MEMORY ===")

    ws_items = [x for x in (workspace_lessons or []) if x.get("actual")]
    if ws_items:
        parts.append("=== WORKSPACE-WIDE REMEMBERED PITFALLS (FROM OTHER SCRAPPED TASKS) ===")
        for x in ws_items[:5]:
            parts.append(
                f"- (from {x.get('task_id')}, ×{x.get('count', 1)}): {x.get('actual')} "
                f"-> AVOID: {x.get('avoidance_rule', '')}"
            )
        parts.append("=== END WORKSPACE MEMORY ===")
    return "\n".join(parts)


_INFRA_DELIVERY_PATTERNS = (
    "timed out",
    "timeout",
    "variant unavailable",
    "conflicts with --effort",
    "missing target file blocks",
    "missing required target file blocks",
    "reasoning_budget_exhausted",
    "finish_reason=length",
    "connection refused",
    "http error 429",
    "quota",
    "rate limit",
    "repetition loop",
    "empty output",
    "opencode run failed",
)


def is_infra_delivery_error(text: str) -> bool:
    """Return True if the error indicates an infrastructure/delivery/thinking-budget failure
    rather than a normal code/verification bug.
    """
    low = str(text or "").lower()
    if not low.strip():
        return False
    return any(p in low for p in _INFRA_DELIVERY_PATTERNS)


def error_signature(rep: dict[str, Any] | None, raw_err: str = "") -> str:
    """Normalized short fingerprint of the primary failure so consecutive identical failures match."""
    parts: list[str] = []
    if rep and isinstance(rep.get("bugs"), list) and rep["bugs"]:
        b0 = rep["bugs"][0]
        parts.append(str(b0.get("actual") or ""))
    if not parts and rep:
        parts.append(str(rep.get("raw_tail") or rep.get("summary") or ""))
    if raw_err:
        parts.append(str(raw_err))
    txt = " | ".join(p for p in parts if p).lower()
    # Strip volatile numbers/timestamps/attempt IDs so identical errors group cleanly
    txt = re.sub(r"attempt\s*#?\d+", "attempt", txt)
    txt = re.sub(r"t\d+-attempt\d+\.txt", "attempt.txt", txt)
    txt = re.sub(r"\b\d+(?:\.\d+)?s\b", "Ns", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:160]


def diagnosis_report_path(workspace_dir: str | Path, task_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(task_id or "task")).strip("._") or "task"
    root = (Path(workspace_dir).resolve() / ".fleet" / "reports").resolve()
    out = (root / f"{safe_id}.diagnosis.json").resolve()
    if not out.is_relative_to(root):
        out = root / "task.diagnosis.json"
    return out


def load_diagnosis_report(workspace_dir: str | Path, task_id: str) -> dict[str, Any]:
    p = diagnosis_report_path(workspace_dir, task_id)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_diagnosis_report(workspace_dir: str | Path, task_id: str, data: dict[str, Any]) -> dict[str, Any]:
    p = diagnosis_report_path(workspace_dir, task_id)
    payload = dict(data)
    payload["task_id"] = str(task_id)
    payload["json_path"] = str(p)
    payload.setdefault("updated_at", time.time())
    _atomic_dump_json(p, payload)
    return payload
