"""Live Markdown status report generator (`.fleet/STATUS.md`) for OpenCode Fleet v2.

Continuously updated atomically on every PlanStore write so the user can open
`.fleet/STATUS.md` in a separate tab (or run `/fleet-status` in OpenCode) to
watch the complete plan, task progress, retry/bug-fix counts, and analysis
verification report in real time.
"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import tempfile
from typing import Any


def format_task_tag(task: dict[str, Any]) -> str:
    st = str(task.get("status") or "pending").lower()
    attempts = int(task.get("attempts") or 0)
    is_bugfix = bool(task.get("is_bugfix") or task.get("recovery_action") in ("fix", "redo"))

    if is_bugfix and st in ("pending", "running"):
        base = f"BUG FIX (try #{max(1, attempts)})"
    elif st == "running":
        base = f"RETRY (try #{attempts})" if attempts > 1 else "ONGOING"
    elif st == "passed":
        if is_bugfix and attempts > 0:
            base = f"CORRECTLY COMPLETED · BUG FIX (try #{attempts})"
        elif attempts > 1:
            base = f"CORRECTLY COMPLETED · RETRY (try #{attempts})"
        else:
            base = "CORRECTLY COMPLETED"
    elif st in ("verify_failed", "missing_files", "failed", "error", "escalate_to_master", "escalated_to_master"):
        tag = f"RETRY (try #{attempts})" if attempts > 1 else f"tries: {attempts}"
        base = f"PARTIALLY COMPLETED (HAS BUGS) · {tag}" if attempts > 0 else "PARTIALLY COMPLETED (HAS BUGS)"
    elif st == "aborted":
        base = "PARTIALLY COMPLETED (HAS BUGS) · ABORTED"
    elif st == "needs_input":
        base = f"NEEDS INPUT ({task.get('error_type') or 'ISSUE'})"
    elif st == "blocked_fatal":
        base = f"FATAL BLOCKER ({task.get('error_type') or 'FATAL'})"
    elif st == "mcp_required":
        base = "MCP REQUIRED"
    else:
        base = "PENDING"
    return f"`{base}`"


def format_check_tag(item: dict[str, Any]) -> str:
    st = str(item.get("status") or "pending").lower()
    act = str(item.get("recovery_action") or "").lower()
    if st == "passed":
        return "`VERIFIED`"
    if st == "failed":
        if act == "fix":
            return "`VALIDATION FAILED` · `BUG FIX`"
        if act == "redo":
            return "`VALIDATION FAILED` · `RETRY`"
        return "`VALIDATION FAILED`"
    if st == "manual_review":
        return "`PENDING (MANUAL REVIEW)`"
    return "`PENDING`"


def render_status_markdown(plan: dict[str, Any]) -> str:
    tasks = list(plan.get("tasks") or [])
    checks = list(plan.get("checklist") or [])
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    counts = {
        "ongoing": sum(1 for t in tasks if str(t.get("status")).lower() == "running"),
        "passed": sum(1 for t in tasks if str(t.get("status")).lower() == "passed"),
        "bugs": sum(
            1
            for t in tasks
            if str(t.get("status")).lower()
            in ("verify_failed", "missing_files", "failed", "error", "escalate_to_master", "escalated_to_master", "aborted")
        ),
        "pending": sum(1 for t in tasks if str(t.get("status") or "pending").lower() == "pending"),
        "verified": sum(1 for c in checks if str(c.get("status")).lower() == "passed"),
        "val_failed": sum(1 for c in checks if str(c.get("status")).lower() == "failed"),
    }

    cx_tier = str(plan.get("complexity_tier") or "").upper()
    cx_score = plan.get("complexity_score")
    phases = list(plan.get("phases") or [])
    cx_badge = f" · **Complexity:** `{cx_tier}` ({cx_score}/10, {len(phases)} phase(s))" if cx_tier and phases else ""
    lines: list[str] = [
        f"# Fleet Status Report — {plan.get('title') or 'Untitled Plan'}",
        "",
        f"> **Updated:** {now_str} · **Plan Status:** `{str(plan.get('status') or 'planned').upper()}` · **Planning Model:** `{plan.get('master') or 'unknown'}`{cx_badge}",
        "",
    ]
    if plan.get("summary"):
        lines.extend([str(plan["summary"]).strip(), ""])

    final_gate = plan.get("final_acceptance_gate")
    if isinstance(final_gate, dict) and final_gate.get("applicable"):
        g_ok = bool(final_gate.get("ok"))
        g_lbl = "`PASS`" if g_ok else "`FAIL`"
        lines.extend([
            "## Final Acceptance Gate (Cross-Sheet ERC + Netlist)",
            "",
            f"- **Status:** {g_lbl} · **Root:** `{final_gate.get('root_schematic') or 'missing'}` · **Sheets:** {final_gate.get('sheet_count', 0)}",
        ])
        for err_ln in (final_gate.get("errors") or []):
            lines.append(f"- **Error:** {str(err_ln)[:300]}")
        lines.append("")

    vw = list(plan.get("verify_warnings") or [])
    if vw:
        lines.extend(["## Weak Verify Gate Warnings", ""])
        for w in vw:
            lines.append(f"- **`{w.get('task_id')}` (`{w.get('code')}`):** {w.get('message')}")
        lines.append("")

    if phases:
        lines.extend([
            "## Phase Gates",
            "",
            "| Phase | Title | Gate Checks | Gate Status |",
            "|---|---|---|---|",
        ])
        from mcp_server.planner import compute_phase_gate_status
        live_gates = compute_phase_gate_status(plan)
        for p in phases:
            pid = str(p.get("id") or "")
            ptitle = str(p.get("title") or pid).replace("|", "/")
            gids = ", ".join(p.get("gate_check_ids") or []) or "—"
            gst = str(live_gates.get(pid) or p.get("gate_status") or "pending").upper()
            lines.append(f"| `{pid}` | {ptitle} | {gids} | `{gst}` |")
        lines.append("")

    lines.extend([
        "## Overview",
        "",
        "| Metric | Count |",
        "|---|---:|",
        f"| `ONGOING` | {counts['ongoing']} |",
        f"| `CORRECTLY COMPLETED` | {counts['passed']} |",
        f"| `PARTIALLY COMPLETED (HAS BUGS)` | {counts['bugs']} |",
        f"| `PENDING` | {counts['pending']} |",
        f"| `VERIFIED` (checks) | {counts['verified']} / {len(checks)} |",
        f"| `VALIDATION FAILED` (checks) | {counts['val_failed']} |",
        "",
        "## Complete Plan & Work Status",
        "",
    ])

    if not tasks:
        lines.append("_No tasks in plan yet._")
    else:
        lines.extend([
            "| ID | Task | Role & Skills | Assigned Endpoint(s) | Last Worker | Tries | Status Tag |",
            "|---|---|---|---|---|---:|---|",
        ])
        for t in tasks:
            tid = str(t.get("id") or "")
            title = str(t.get("title") or tid).replace("|", "/")
            role = str(t.get("role") or "coding").upper()
            skills = ", ".join(t.get("skills_needed") or []) or "—"
            eps = ", ".join(t.get("assigned_endpoints") or []) or "_unassigned_"
            worker = str(t.get("last_worker") or "—")
            tries = int(t.get("attempts") or 0)
            lines.append(
                f"| `{tid}` | {title} | `{role}` ({skills}) | {eps} | {worker} | {tries} | {format_task_tag(t)} |"
            )

        errs = [(str(t.get("id")), str(t.get("last_error") or "").strip()) for t in tasks if t.get("last_error")]
        if errs:
            lines.extend(["", "### Task Notes / Errors", ""])
            for tid, err in errs:
                lines.append(f"- **`{tid}`:** {err[:280].replace(chr(10), ' ')}")

    lines.extend(["", "## Analysis & Verification Report", ""])
    if not checks:
        lines.append("_No checklist items defined yet._")
    else:
        lines.extend([
            "| ID | Check | Linked Task | Assigned Endpoint(s) | Verify Command | Status Tag |",
            "|---|---|---|---|---|---|",
        ])
        for c in checks:
            cid = str(c.get("id") or "")
            desc = str(c.get("description") or "").replace("|", "/")
            lt = f"`{c['task_id']}`" if c.get("task_id") else "—"
            eps = ", ".join(c.get("assigned_endpoints") or []) or "_unassigned_"
            cmd = f"`{str(c.get('verify_cmd') or '').replace('|', '/')}`" if c.get("verify_cmd") else "—"
            lines.append(f"| `{cid}` | {desc} | {lt} | {eps} | {cmd} | {format_check_tag(c)} |")

        ev = [(str(c.get("id")), str(c.get("evidence") or "").strip()) for c in checks if c.get("evidence")]
        if ev:
            lines.extend(["", "### Check Evidence", ""])
            for cid, text in ev:
                lines.append(f"- **`{cid}`:** {text[:280].replace(chr(10), ' ')}")

    lines.append("")
    return "\n".join(lines)


def write_status_report(workspace: Path, plan: dict[str, Any]) -> Path:
    """Atomically write `.fleet/STATUS.md` so another tab can read it live safely."""
    from orchestrator.state import atomic_write_text
    out_path = Path(workspace).resolve() / ".fleet" / "STATUS.md"
    atomic_write_text(out_path, render_status_markdown(plan))
    return out_path
