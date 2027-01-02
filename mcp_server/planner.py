"""Structured Plan & Verification Checklist store (.fleet/plan.json) for Fleet v2."""
from __future__ import annotations

import copy
from pathlib import Path
import re
import threading
import time
from typing import Any

from orchestrator.state import atomic_write_json, file_lock, load_json_safe
from mcp_server.status_report import write_status_report
from mcp_server.verify_report import default_retry_budget

_PLAN_LOCK = threading.Lock()

VALID_ROLES = ("coding", "graphics", "math", "research", "analyzer", "cad", "pcb", "general")
ROLE_LABELS = {
    "coding": "Coding Agent",
    "graphics": "Graphics Agent",
    "math": "Math Agent",
    "research": "Research Agent",
    "analyzer": "Analyser Agent",
    "cad": "CAD Agent",
    "pcb": "PCB Agent",
    "general": "General Agent",
}
_DONE_STATUSES = ("passed", "escalate_to_master", "escalated_to_master")
ARCHIVED_TASK_STATUSES = ("discarded", "superseded", "split")
_EDITABLE_DIFF_FIELDS = (
    "title",
    "instruction",
    "role",
    "phase_id",
    "complexity",
    "retry_budget",
    "verify_cmd",
    "depends_on",
    "assigned_endpoints",
    "skills_needed",
    "target_files",
    "context_files",
    "datasheet_refs",
    "components_spec",
    "connections_spec",
    "placement_spec",
)


class PlanOverwriteGuardError(RuntimeError):
    """Raised when `save_plan(mode='guard')` refuses to overwrite existing work."""

    def __init__(self, message: str, counts: dict[str, int]):
        super().__init__(message)
        self.counts = counts


def is_archived_task(task: dict[str, Any]) -> bool:
    """Return True if a task is preserved only as history (discarded/superseded/split)."""
    return str(task.get("status") or "").strip().lower() in ARCHIVED_TASK_STATUSES


def compute_plan_counts(plan: dict[str, Any]) -> dict[str, int]:
    """Compute active vs archived task and active check counters."""
    tasks = list(plan.get("tasks") or [])
    checks = list(plan.get("checklist") or [])
    active_tasks = [t for t in tasks if not is_archived_task(t)]
    archived_tasks = [t for t in tasks if is_archived_task(t)]
    active_checks = [c for c in checks if str(c.get("status") or "").lower() != "archived"]
    return {
        "active_total": len(active_tasks),
        "active_passed": sum(1 for t in active_tasks if str(t.get("status") or "").lower() == "passed"),
        "active_pending": sum(1 for t in active_tasks if str(t.get("status") or "pending").lower() in ("pending", "redo")),
        "active_failed": sum(1 for t in active_tasks if str(t.get("status") or "").lower() in ("failed", "verify_failed", "aborted", "blocked_fatal")),
        "archived_count": len(archived_tasks),
        "checks_total": len(active_checks),
        "checks_passed": sum(1 for c in active_checks if str(c.get("status") or "").lower() == "passed"),
    }


def _short_val(val: Any, limit: int = 240) -> Any:
    if isinstance(val, list):
        return [str(x)[:160] for x in val]
    if isinstance(val, str):
        return val if len(val) <= limit else val[:limit] + "…"
    return val


def compute_task_diff(old_task: dict[str, Any], patch: dict[str, Any]) -> list[dict[str, Any]]:
    """Compute field-level before/after diff entries for an edited task."""
    diffs: list[dict[str, Any]] = []
    for f in _EDITABLE_DIFF_FIELDS:
        if f not in patch:
            continue
        old_v = old_task.get(f)
        new_v = patch.get(f)
        if old_v == new_v:
            continue
        if isinstance(old_v, list) or isinstance(new_v, list):
            ol = [str(x) for x in (old_v or [])]
            nl = [str(x) for x in (new_v or [])]
            if ol == nl:
                continue
            added = [x for x in nl if x not in ol]
            removed = [x for x in ol if x not in nl]
            kind = "added" if (added and not removed and not ol) else ("removed" if (removed and not added and not nl) else "modified")
            diffs.append({
                "field": f,
                "kind": kind,
                "before": _short_val(ol),
                "after": _short_val(nl),
                "added": added,
                "removed": removed,
            })
        else:
            os_v = "" if old_v is None else old_v
            ns_v = "" if new_v is None else new_v
            if os_v == ns_v:
                continue
            kind = "added" if (os_v == "" and ns_v != "") else ("removed" if (ns_v == "" and os_v != "") else "modified")
            diffs.append({
                "field": f,
                "kind": kind,
                "before": _short_val(os_v),
                "after": _short_val(ns_v),
            })
    return diffs


def _collect_downstream_ids(tasks: list[dict[str, Any]], source_id: str) -> set[str]:
    """Return all transitive active downstream task IDs depending on `source_id`."""
    children: dict[str, list[str]] = {}
    for t in tasks:
        tid = str(t.get("id") or "").strip()
        if not tid or is_archived_task(t):
            continue
        for d in (t.get("depends_on") or []):
            ds = str(d).strip()
            if ds:
                children.setdefault(ds, []).append(tid)
    seen: set[str] = set()
    stack = list(children.get(source_id) or [])
    while stack:
        cur = stack.pop()
        if cur in seen or cur == source_id:
            continue
        seen.add(cur)
        stack.extend(children.get(cur) or [])
    return seen

DOMAIN_FOR_MCP: dict[str, str] = {
    "kicad": "pcb",
    "freecad": "cad",
    "blender": "blender",
}


def detect_required_mcps(task: dict[str, Any]) -> list[str]:
    """Return required external MCP servers (`kicad` | `freecad` | `blender`) for a task."""
    explicit = task.get("required_mcps")
    if isinstance(explicit, list) and explicit:
        return list(dict.fromkeys(str(m).strip().lower() for m in explicit if str(m).strip()))
    role = str(task.get("role") or "").strip().lower()
    blob = " ".join([
        str(task.get("title") or ""),
        str(task.get("instruction") or ""),
        " ".join(str(s) for s in (task.get("skills_needed") or [])),
        " ".join(str(f) for f in (task.get("target_files") or [])),
    ]).lower()
    out: list[str] = []
    if role == "pcb" or re.search(r"\b(?:kicad|kicad-cli)\b", blob) or ".kicad_sch" in blob or ".kicad_pcb" in blob:
        out.append("kicad")
    if role == "cad" or re.search(r"\bfreecad\b", blob) or ".fcstd" in blob or ".step" in blob:
        out.append("freecad")
    if role == "graphics" or re.search(r"\b(?:blender|bpy)\b", blob) or ".blend" in blob:
        out.append("blender")
    return out


def compute_task_waves(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Topologically group tasks into parallel execution waves from `depends_on`.

    Returns:
      - waves:   {task_id: 1-indexed wave number}
      - unlocks: {task_id: [child task IDs that directly depend on it]}
      - grouped: [(wave_num, [task_dict, ...]), ...] in execution order
      - max_wave: int
      - cycles:  [task_ids involved in circular dependencies]
    """
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for t in tasks or []:
        tid = str(t.get("id") or "").strip()
        if tid and tid not in by_id:
            by_id[tid] = t
            order.append(tid)

    unlocks: dict[str, list[str]] = {tid: [] for tid in order}
    deps_map: dict[str, list[str]] = {}
    for tid in order:
        raw_deps = [str(d).strip() for d in (by_id[tid].get("depends_on") or []) if str(d).strip()]
        valid_deps = [d for d in raw_deps if d in by_id and d != tid]
        deps_map[tid] = valid_deps
        for d in valid_deps:
            if tid not in unlocks[d]:
                unlocks[d].append(tid)

    waves: dict[str, int] = {}
    remaining = set(order)
    wave_num = 1
    while remaining:
        ready = [tid for tid in order if tid in remaining and all(d in waves for d in deps_map[tid])]
        if not ready:
            break
        for tid in ready:
            waves[tid] = wave_num
            remaining.remove(tid)
        wave_num += 1

    cycles = [tid for tid in order if tid in remaining]
    max_wave = max(waves.values(), default=0)
    grouped: list[tuple[int, list[dict[str, Any]]]] = []
    for w in range(1, max_wave + 1):
        grouped.append((w, [by_id[tid] for tid in order if waves.get(tid) == w]))
    if cycles:
        grouped.append((max_wave + 1, [by_id[tid] for tid in cycles]))
    return {
        "waves": waves,
        "unlocks": unlocks,
        "grouped": grouped,
        "max_wave": max_wave,
        "cycles": cycles,
    }


def score_complexity(tasks: list[dict[str, Any]], checklist: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Deterministically score problem complexity (0-10) to bifurcate phase count.

    Mapping:
      - 0-2 pts -> simple   (1 phase)
      - 3-5 pts -> moderate (2 phases)
      - 6-10 pts -> complex (3-5 phases)
    """
    tasks = list(tasks or [])
    checklist = list(checklist or [])
    files: set[str] = set()
    roles: set[str] = set()
    risk_hits = 0
    risk_kw_hi = ("auth", "oauth", "token", "network", "zerotier", "blender", "freecad", "kicad", "cad", "pcb", "migration", "gpu")
    risk_kw_med = ("json", "sqlite", "db", "database", "subprocess", "http", "api", "socket", "async", "thread")
    has_med = False
    for t in tasks:
        for f in (t.get("target_files") or []):
            if str(f).strip():
                files.add(str(f).strip())
        role = str(t.get("role") or "coding").strip().lower()
        roles.add(role)
        blob = " ".join([
            str(t.get("title") or ""),
            str(t.get("instruction") or ""),
            " ".join(str(s) for s in (t.get("skills_needed") or [])),
        ]).lower()
        if role in ("graphics", "cad", "pcb") or any(k in blob for k in risk_kw_hi):
            risk_hits += 1
        elif any(k in blob for k in risk_kw_med):
            has_med = True

    wave_depth = compute_task_waves(tasks)["max_wave"] if tasks else 0
    n_files = len(files) or len(tasks)
    n_roles = len(roles)
    n_checks = len(checklist)

    s_files = 0 if n_files <= 2 else (1 if n_files <= 5 else 2)
    s_depth = 0 if wave_depth <= 1 else (1 if wave_depth == 2 else 2)
    s_roles = 0 if n_roles <= 1 else (1 if n_roles == 2 else 2)
    s_risk = 2 if risk_hits > 0 else (1 if has_med else 0)
    s_verify = 0 if n_checks <= 2 else (1 if n_checks <= 5 else 2)

    score = s_files + s_depth + s_roles + s_risk + s_verify
    if score <= 2:
        tier = "simple"
        rec_phases = 1
    elif score <= 5:
        tier = "moderate"
        rec_phases = 2
    else:
        tier = "complex"
        rec_phases = min(5, max(3, wave_depth))

    return {
        "score": score,
        "tier": tier,
        "recommended_phases": rec_phases,
        "signals": {
            "files": s_files,
            "depth": s_depth,
            "domains": s_roles,
            "risk": s_risk,
            "verification": s_verify,
        },
    }


def build_phases(
    tasks: list[dict[str, Any]],
    checklist: list[dict[str, Any]],
    provided_phases: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Normalize model-provided phases or auto-derive phases from task waves."""
    task_ids = [str(t.get("id") or "") for t in tasks if t.get("id")]
    task_to_checks: dict[str, list[str]] = {}
    for c in checklist:
        tid = str(c.get("task_id") or "").strip()
        cid = str(c.get("id") or "").strip()
        if tid and cid:
            task_to_checks.setdefault(tid, []).append(cid)

    phases: list[dict[str, Any]] = []
    if provided_phases and isinstance(provided_phases, list):
        for idx, p in enumerate(provided_phases[:5], 1):
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or f"p{idx}").strip()
            phases.append({
                "id": pid,
                "title": str(p.get("title") or f"Phase {idx}").strip(),
                "gate_check_ids": [str(x).strip() for x in (p.get("gate_check_ids") or []) if str(x).strip()],
                "gate_status": str(p.get("gate_status") or "pending").lower(),
                "unlocks_phase": "",
            })

    if not phases:
        wave_info = compute_task_waves(tasks)
        grouped = wave_info["grouped"]
        if not grouped or len(grouped) == 1:
            phases = [{
                "id": "p1",
                "title": "Implementation & Verification",
                "gate_check_ids": [str(c.get("id") or "") for c in checklist if c.get("id")],
                "gate_status": "pending",
                "unlocks_phase": "",
            }]
            for t in tasks:
                t["phase_id"] = "p1"
        else:
            # Cap auto-derived phases at 5 by merging trailing waves if needed
            max_p = min(5, len(grouped))
            buckets: list[list[dict[str, Any]]] = [[] for _ in range(max_p)]
            for w_idx, (_wn, w_tasks) in enumerate(grouped):
                b_idx = min(max_p - 1, w_idx)
                buckets[b_idx].extend(w_tasks)
            default_names = ["Foundation & Contracts", "Core Modules (Parallel)", "Integration", "Verification & Polish", "Final Gate"]
            for i, b_tasks in enumerate(buckets, 1):
                pid = f"p{i}"
                gate_ids: list[str] = []
                for t in b_tasks:
                    t["phase_id"] = pid
                    gate_ids.extend(task_to_checks.get(str(t.get("id") or ""), []))
                title = default_names[i - 1] if i <= len(default_names) else f"Phase {i}"
                if len(buckets) == 2 and i == 2:
                    title = "Integration & Verification"
                phases.append({
                    "id": pid,
                    "title": title,
                    "gate_check_ids": list(dict.fromkeys(gate_ids)),
                    "gate_status": "pending",
                    "unlocks_phase": "",
                })
    else:
        valid_pids = {p["id"] for p in phases}
        for t in tasks:
            if str(t.get("phase_id") or "") not in valid_pids:
                t["phase_id"] = phases[0]["id"]
        # Ensure each phase links checks belonging to its tasks when gate_check_ids omitted
        for p in phases:
            if not p["gate_check_ids"]:
                pid = p["id"]
                gids: list[str] = []
                for t in tasks:
                    if t.get("phase_id") == pid:
                        gids.extend(task_to_checks.get(str(t.get("id") or ""), []))
                p["gate_check_ids"] = list(dict.fromkeys(gids))

    # Tag checks with their phase_id and link unlocks_phase
    task_phase = {str(t.get("id") or ""): str(t.get("phase_id") or phases[0]["id"]) for t in tasks if t.get("id")}
    check_phase: dict[str, str] = {}
    for p in phases:
        for cid in p["gate_check_ids"]:
            check_phase[cid] = p["id"]
    for c in checklist:
        cid = str(c.get("id") or "")
        tid = str(c.get("task_id") or "")
        if not c.get("phase_id"):
            c["phase_id"] = check_phase.get(cid) or task_phase.get(tid) or phases[-1]["id"]
    for i in range(len(phases) - 1):
        phases[i]["unlocks_phase"] = phases[i + 1]["id"]
    if not task_ids:
        return phases
    return phases


def compute_phase_gate_status(plan: dict[str, Any]) -> dict[str, str]:
    """Compute live gate status (`pending` | `verified` | `failed`) per phase."""
    tasks = list(plan.get("tasks") or [])
    checks = list(plan.get("checklist") or [])
    phases = list(plan.get("phases") or [])
    if not phases:
        return {}
    check_by_id = {str(c.get("id") or ""): c for c in checks if c.get("id")}
    out: dict[str, str] = {}
    for p in phases:
        pid = str(p.get("id") or "")
        gids = [str(x) for x in (p.get("gate_check_ids") or []) if str(x) in check_by_id]
        if gids:
            statuses = [str(check_by_id[g].get("status") or "pending").lower() for g in gids]
            if any(s == "failed" for s in statuses):
                out[pid] = "failed"
            elif all(s == "passed" for s in statuses):
                out[pid] = "verified"
            else:
                out[pid] = "pending"
        else:
            p_tasks = [t for t in tasks if str(t.get("phase_id") or "") == pid and not is_archived_task(t)]
            if not p_tasks:
                out[pid] = "pending"
            else:
                t_sts = [str(t.get("status") or "pending").lower() for t in p_tasks]
                if any(s in ("failed", "error", "verify_failed", "missing_files", "aborted", "blocked_fatal") for s in t_sts):
                    out[pid] = "failed"
                elif all(s == "passed" for s in t_sts):
                    out[pid] = "verified"
                else:
                    out[pid] = "pending"
    return out


class PlanStore:
    """Persists the task graph created in Planning Mode and verified in Execution/Analysis modes."""

    def __init__(self, workspace_dir: str | Path):
        self.workspace = Path(workspace_dir).resolve()
        self.plan_path = self.workspace / ".fleet" / "plan.json"
        self.status_path = self.workspace / ".fleet" / "STATUS.md"
        self.revisions_dir = self.plan_path.parent / "revisions"

    def _next_rev_num(self, plan: dict[str, Any]) -> int:
        hist = list(plan.get("revision_history") or [])
        max_h = max((int(h.get("rev") or 0) for h in hist), default=0)
        cur = int(plan.get("revision") or 0)
        on_disk = 0
        if self.revisions_dir.is_dir():
            for fp in self.revisions_dir.glob("rev_*.json"):
                m = re.match(r"rev_(\d+)\.json$", fp.name)
                if m:
                    on_disk = max(on_disk, int(m.group(1)))
        return max(cur, max_h, on_disk) + 1

    def _snapshot_plan_locked(self, plan: dict[str, Any], reason: str, summary: str = "") -> dict[str, Any]:
        """Write an immutable snapshot of `plan` to `.fleet/revisions/rev_XXXX.json`."""
        self.revisions_dir.mkdir(parents=True, exist_ok=True)
        rev = self._next_rev_num(plan)
        snap_file = f"rev_{rev:04d}.json"
        snap_path = self.revisions_dir / snap_file
        counts = compute_plan_counts(plan)
        now = time.time()
        entry = {
            "rev": rev,
            "file": snap_file,
            "reason": str(reason or "update"),
            "summary": str(summary or "")[:300],
            "timestamp": now,
            "counts": counts,
        }
        payload = {
            "rev": rev,
            "reason": entry["reason"],
            "summary": entry["summary"],
            "timestamp": now,
            "counts": counts,
            "plan": copy.deepcopy(plan),
        }
        atomic_write_json(snap_path, payload)
        hist = list(plan.get("revision_history") or [])
        hist.append(entry)
        plan["revision_history"] = hist[-100:]
        plan["revision"] = rev
        return entry

    def list_revisions(self) -> list[dict[str, Any]]:
        """Return saved immutable snapshots sorted oldest -> newest."""
        out: list[dict[str, Any]] = []
        if not self.revisions_dir.is_dir():
            return out
        for fp in sorted(self.revisions_dir.glob("rev_*.json")):
            data = load_json_safe(fp, {})
            if not data:
                continue
            out.append({
                "rev": int(data.get("rev") or 0),
                "file": fp.name,
                "reason": str(data.get("reason") or ""),
                "summary": str(data.get("summary") or ""),
                "timestamp": float(data.get("timestamp") or 0.0),
                "counts": dict(data.get("counts") or {}),
            })
        return sorted(out, key=lambda x: x["rev"])

    def restore_revision(self, rev: int) -> dict[str, Any]:
        """Restore `.fleet/plan.json` to snapshot `rev`, snapshotting the current state first."""
        snap_path = self.revisions_dir / f"rev_{int(rev):04d}.json"
        if not snap_path.is_file():
            raise FileNotFoundError(f"Revision {rev} not found at {snap_path}")
        with _PLAN_LOCK, file_lock(self.plan_path):
            cur = self.load_plan()
            if cur:
                self._snapshot_plan_locked(cur, reason="pre_restore", summary=f"Auto-backup before restoring rev {rev}")
                merged_hist = list(cur.get("revision_history") or [])
                next_rev = int(cur.get("revision") or 0) + 1
            else:
                merged_hist = []
                next_rev = int(rev) + 1
            snap = load_json_safe(snap_path, {})
            restored = copy.deepcopy(snap.get("plan") or {})
            if not restored:
                raise ValueError(f"Snapshot {snap_path} is empty or invalid")
            restored["revision"] = next_rev
            restored["revision_history"] = merged_hist
            restored["restored_from_rev"] = int(rev)
            restored["updated_at"] = time.time()
            atomic_write_json(self.plan_path, restored)
            self._sync_status_md(restored)
            return restored
        self.status_path = self.workspace / ".fleet" / "STATUS.md"

    def _sync_status_md(self, plan: dict[str, Any]) -> None:
        try:
            write_status_report(self.workspace, plan)
        except Exception:
            pass

    def save_plan(
        self,
        title: str,
        summary: str,
        tasks: list[dict[str, Any]],
        checklist: list[dict[str, Any]],
        master: str = "deepseek",
        phases: list[dict[str, Any]] | None = None,
        complexity_score: int | None = None,
        complexity_tier: str = "",
        mode: str = "guard",
    ) -> dict[str, Any]:
        mode_norm = str(mode or "guard").strip().lower()
        if mode_norm not in ("guard", "merge", "overwrite"):
            mode_norm = "guard"
        existing = self.load_plan() if self.plan_path.is_file() else {}
        existing_tasks = list(existing.get("tasks") or []) if existing else []
        has_work = any(
            str(t.get("status") or "pending").lower() not in ("pending",) or int(t.get("attempts") or 0) > 0
            for t in existing_tasks
        )
        if existing_tasks and mode_norm == "guard" and (has_work or int(existing.get("revision") or 0) > 0):
            counts = compute_plan_counts(existing)
            raise PlanOverwriteGuardError(
                f"Existing plan has {counts['active_passed']}/{counts['active_total']} active passed task(s) "
                f"(+{counts['archived_count']} archived). Refusing silent overwrite. "
                "Use `fleet_update_plan` for delta edits (add/edit/replace/split/discard), "
                "or call `fleet_save_plan` with `mode='merge'` to preserve untouched passed tasks, "
                "or `mode='overwrite'` (auto-backs up old plan to .fleet/revisions/).",
                counts=counts,
            )

        if existing_tasks and mode_norm == "merge":
            existing_by_id = {str(t.get("id") or ""): t for t in existing_tasks if t.get("id")}
            ops: list[dict[str, Any]] = []
            for raw_t in tasks:
                tid = str(raw_t.get("id") or "").strip()
                if not tid or tid not in existing_by_id:
                    ops.append({"op": "add", "task": dict(raw_t)})
                else:
                    old_t = existing_by_id[tid]
                    if is_archived_task(old_t):
                        continue
                    diff = compute_task_diff(old_t, raw_t)
                    if diff:
                        ops.append({"op": "edit", "task_id": tid, "changes": dict(raw_t)})
            if not ops:
                return existing
            return self.update_plan_delta(
                operations=ops,
                summary=f"Merged plan update: {summary or title}",
                author=master,
            )
        norm_tasks = []
        for idx, t in enumerate(tasks):
            role = str(t.get("role") or "coding").strip().lower()
            if role not in VALID_ROLES:
                role = "general"
            raw_skills = t.get("skills_needed") or []
            skills = [str(s).strip() for s in raw_skills if str(s).strip()] if isinstance(raw_skills, list) else []
            raw_eps = t.get("assigned_endpoints") or []
            endpoints = [str(e).strip() for e in raw_eps if str(e).strip()][:1] if isinstance(raw_eps, list) else []
            raw_deps = t.get("depends_on") or []
            depends_on = [str(d).strip() for d in raw_deps if str(d).strip()] if isinstance(raw_deps, list) else []
            cx_level = str(t.get("complexity") or "medium").lower()
            raw_rb = t.get("retry_budget")
            retry_budget = int(raw_rb) if isinstance(raw_rb, (int, float)) and int(raw_rb) >= 0 else default_retry_budget(cx_level)
            norm_tasks.append({
                "id": str(t.get("id") or f"task-{idx + 1}"),
                "title": str(t.get("title") or t.get("instruction", "")[:60]),
                "instruction": str(t.get("instruction") or ""),
                "complexity": cx_level,
                "retry_budget": retry_budget,
                "phase_id": str(t.get("phase_id") or "").strip(),
                "role": role,
                "skills_needed": skills,
                "depends_on": depends_on,
                "assigned_endpoints": endpoints,
                "assigned_node": str(t.get("assigned_node") or "auto"),
                "preferred_model": str(t.get("preferred_model") or ""),
                "target_files": list(t.get("target_files") or []),
                "context_files": list(t.get("context_files") or []),
                "datasheet_refs": list(t.get("datasheet_refs") or []),
                "components_spec": list(t.get("components_spec") or []),
                "connections_spec": list(t.get("connections_spec") or []),
                "placement_spec": list(t.get("placement_spec") or []),
                "verify_cmd": str(t.get("verify_cmd") or ""),
                "status": "pending",
                "attempts": 0,
                "bug_count": 0,
                "bug_history": [],
                "stagnated": False,
                "paused_branch": False,
                "required_mcps": detect_required_mcps(t),
                "missing_mcps": [],
                "verify_report_path": "",
                "last_worker": "",
                "last_error": "",
            })

        norm_checks = []
        for idx, c in enumerate(checklist):
            if isinstance(c, str):
                norm_checks.append({
                    "id": f"chk-{idx + 1}",
                    "description": c,
                    "verify_cmd": "",
                    "task_id": "",
                    "phase_id": "",
                    "assigned_endpoints": [],
                    "last_endpoint": "",
                    "recovery_action": "recheck",
                    "status": "pending",
                    "evidence": "",
                })
            else:
                raw_eps = c.get("assigned_endpoints") or []
                eps = [str(e).strip() for e in raw_eps if str(e).strip()] if isinstance(raw_eps, list) else []
                norm_checks.append({
                    "id": str(c.get("id") or f"chk-{idx + 1}"),
                    "description": str(c.get("description") or ""),
                    "verify_cmd": str(c.get("verify_cmd") or ""),
                    "task_id": str(c.get("task_id") or ""),
                    "phase_id": str(c.get("phase_id") or "").strip(),
                    "assigned_endpoints": eps,
                    "last_endpoint": str(c.get("last_endpoint") or ""),
                    "recovery_action": str(c.get("recovery_action") or "recheck"),
                    "status": "pending",
                    "evidence": "",
                })

        cx = score_complexity(norm_tasks, norm_checks)
        norm_phases = build_phases(norm_tasks, norm_checks, provided_phases=phases)
        final_score = int(complexity_score) if isinstance(complexity_score, (int, float)) else cx["score"]
        final_tier = str(complexity_tier or cx["tier"]).strip().lower()
        if final_tier not in ("simple", "moderate", "complex"):
            final_tier = cx["tier"]

        from mcp_server.plan_analyzer import audit_verify_cmd_strength
        from mcp_server.pcb_template import is_cad_blender_task, is_pcb_task

        verify_warnings: list[dict[str, Any]] = []
        for nt in norm_tasks:
            sk = "pcb-design" if is_pcb_task(nt) else ("cad-blender" if is_cad_blender_task(nt) else "coding-architecture")
            verify_warnings.extend(audit_verify_cmd_strength(nt, sk))

        plan = {
            "version": 2,
            "title": str(title or "Untitled Fleet Plan"),
            "summary": str(summary or ""),
            "master": master,
            "status": "planned",
            "complexity_score": final_score,
            "complexity_tier": final_tier,
            "complexity_signals": cx["signals"],
            "phases": norm_phases,
            "created_at": time.time(),
            "updated_at": time.time(),
            "tasks": norm_tasks,
            "checklist": norm_checks,
            "verify_warnings": verify_warnings,
            "selected_task_ids": [],
            "selected_check_ids": [],
        }
        with _PLAN_LOCK, file_lock(self.plan_path):
            prev_hist: list[dict[str, Any]] = []
            prev_rev = 0
            if existing_tasks and mode_norm == "overwrite":
                cur_existing = self.load_plan()
                if cur_existing:
                    self._snapshot_plan_locked(cur_existing, reason="overwrite_backup", summary=f"Backup before overwrite: {title}")
                    prev_hist = list(cur_existing.get("revision_history") or [])
                    prev_rev = int(cur_existing.get("revision") or 0)
            plan["revision"] = prev_rev + 1
            plan["revision_history"] = prev_hist
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
        return plan

    def _normalize_new_task(self, raw_t: dict[str, Any], default_id: str, fallback_phase: str = "", fallback_role: str = "coding") -> dict[str, Any]:
        role = str(raw_t.get("role") or fallback_role).strip().lower()
        if role not in VALID_ROLES:
            role = "general"
        cx = str(raw_t.get("complexity") or "medium").lower()
        raw_rb = raw_t.get("retry_budget")
        rb = int(raw_rb) if isinstance(raw_rb, (int, float)) and int(raw_rb) >= 0 else default_retry_budget(cx)
        raw_eps = raw_t.get("assigned_endpoints") or []
        if not raw_eps and raw_t.get("assigned_endpoint"):
            raw_eps = [raw_t.get("assigned_endpoint")]
        endpoints = [str(e).strip() for e in raw_eps if str(e).strip()][:1]
        nt: dict[str, Any] = {
            "id": str(raw_t.get("id") or default_id).strip(),
            "title": str(raw_t.get("title") or str(raw_t.get("instruction") or default_id)[:60]),
            "instruction": str(raw_t.get("instruction") or ""),
            "complexity": cx,
            "retry_budget": max(1, min(50, rb)),
            "phase_id": str(raw_t.get("phase_id") or fallback_phase).strip(),
            "role": role,
            "skills_needed": list(raw_t.get("skills_needed") or []),
            "depends_on": [str(d).strip() for d in (raw_t.get("depends_on") or []) if str(d).strip()],
            "assigned_endpoints": endpoints,
            "assigned_node": str(raw_t.get("assigned_node") or "auto"),
            "preferred_model": str(raw_t.get("preferred_model") or ""),
            "target_files": list(raw_t.get("target_files") or []),
            "context_files": list(raw_t.get("context_files") or []),
            "datasheet_refs": list(raw_t.get("datasheet_refs") or []),
            "components_spec": list(raw_t.get("components_spec") or []),
            "connections_spec": list(raw_t.get("connections_spec") or []),
            "placement_spec": list(raw_t.get("placement_spec") or []),
            "verify_cmd": str(raw_t.get("verify_cmd") or ""),
            "status": "pending",
            "attempts": 0,
            "bug_count": 0,
            "bug_history": [],
            "stagnated": False,
            "paused_branch": False,
            "missing_mcps": [],
            "verify_report_path": "",
            "last_worker": "",
            "last_error": "",
        }
        nt["required_mcps"] = detect_required_mcps(nt)
        return nt

    def update_plan_delta(
        self,
        operations: list[dict[str, Any]],
        summary: str = "",
        author: str = "",
    ) -> dict[str, Any]:
        """Apply non-destructive delta ops (`add`, `edit`, `discard`, `replace`, `split`)
        to `.fleet/plan.json`, snapshotting the previous state to `.fleet/revisions/` first.
        """
        if not operations:
            raise ValueError("operations must contain at least one update operation")

        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            self._snapshot_plan_locked(plan, reason="delta_update", summary=summary or f"{len(operations)} plan op(s)")
            new_rev = int(plan.get("revision") or 1)
            tasks = list(plan.get("tasks") or [])
            checks = list(plan.get("checklist") or [])
            phases = list(plan.get("phases") or [])
            existing_cids = {str(c.get("id") or "") for c in checks if c.get("id")}
            change_log = list(plan.get("change_log") or [])
            op_summaries: list[str] = []

            def _make_check(t: dict[str, Any], rc: dict[str, Any] | None = None) -> dict[str, Any]:
                cid = str((rc or {}).get("id") or f"chk_{t['id']}").strip()
                while cid in existing_cids:
                    cid = f"{cid}_r"
                existing_cids.add(cid)
                return {
                    "id": cid,
                    "description": str((rc or {}).get("description") or f"Verify {t['title']}"),
                    "verify_cmd": str((rc or {}).get("verify_cmd") or t.get("verify_cmd") or ""),
                    "task_id": t["id"],
                    "phase_id": str(t.get("phase_id") or ""),
                    "assigned_endpoints": [],
                    "recovery_action": "recheck",
                    "status": "pending",
                    "evidence": "",
                }

            def _archive_checks_for(old_tid: str, phase_add_cids: list[str] | None = None, target_phase: str = "") -> None:
                rem: set[str] = set()
                for c in checks:
                    if str(c.get("task_id") or "") == old_tid and str(c.get("status") or "").lower() != "archived":
                        rem.add(str(c.get("id") or ""))
                        c["status"] = "archived"
                for p in phases:
                    gids = [str(g) for g in (p.get("gate_check_ids") or []) if str(g) not in rem]
                    if phase_add_cids and str(p.get("id") or "") == target_phase:
                        gids.extend(phase_add_cids)
                    p["gate_check_ids"] = list(dict.fromkeys(gids))

            def _unique_tid(cand: str, fallback_base: str) -> str:
                used = {str(t.get("id") or "") for t in tasks}
                c = str(cand or "").strip() or fallback_base
                if c not in used:
                    return c
                n = 1
                while f"{c}_r{n}" in used:
                    n += 1
                return f"{c}_r{n}"

            for op_spec in operations:
                op = str(op_spec.get("op") or "").strip().lower()
                if op == "add":
                    raw_t = dict(op_spec.get("task") or op_spec)
                    default_id = f"t_add_{len(tasks) + 1}"
                    tid = _unique_tid(str(raw_t.get("id") or ""), default_id)
                    raw_t["id"] = tid
                    fb_phase = str(raw_t.get("phase_id") or (phases[-1]["id"] if phases else ""))
                    nt = self._normalize_new_task(raw_t, default_id=tid, fallback_phase=fb_phase)
                    nt["change_type"] = "added"
                    nt["added_in_rev"] = new_rev
                    if raw_t.get("parent_task_id"):
                        nt["parent_task_id"] = str(raw_t["parent_task_id"])
                        nt["is_subtask"] = True
                    # Insert after parent or specified after_task_id when supplied
                    after_id = str(op_spec.get("after_task_id") or nt.get("parent_task_id") or "").strip()
                    ins_idx = next((i + 1 for i, t in enumerate(tasks) if str(t.get("id") or "") == after_id), len(tasks))
                    tasks.insert(ins_idx, nt)
                    new_chk = _make_check(nt, op_spec.get("check"))
                    checks.append(new_chk)
                    for p in phases:
                        if str(p.get("id") or "") == nt["phase_id"]:
                            gids = list(p.get("gate_check_ids") or [])
                            gids.append(new_chk["id"])
                            p["gate_check_ids"] = list(dict.fromkeys(gids))
                    op_summaries.append(f"+ added {tid}")

                elif op == "edit":
                    tid = str(op_spec.get("task_id") or "").strip()
                    t_idx = next((i for i, t in enumerate(tasks) if str(t.get("id") or "") == tid), -1)
                    if t_idx < 0:
                        raise KeyError(f"edit: task '{tid}' not found")
                    old_t = tasks[t_idx]
                    patch = dict(op_spec.get("changes") or op_spec.get("task") or {})
                    if not patch:
                        continue
                    diff = compute_task_diff(old_t, patch)
                    if not diff:
                        continue
                    prev_st = str(old_t.get("status") or "pending").lower()
                    prev_attempts = int(old_t.get("attempts") or 0)
                    for f in _EDITABLE_DIFF_FIELDS:
                        if f in patch:
                            old_t[f] = copy.deepcopy(patch[f])
                    old_t["required_mcps"] = detect_required_mcps(old_t)
                    prev_diffs = list(old_t.get("change_diff") or [])
                    for d in diff:
                        d["rev"] = new_rev
                    old_t["change_diff"] = (prev_diffs + diff)[-40:]
                    old_t["change_type"] = "edited"
                    old_t["edited_in_rev"] = new_rev
                    old_t["needs_review"] = False
                    old_t["review_reason"] = ""
                    if op_spec.get("reason"):
                        old_t["edit_reason"] = str(op_spec["reason"])[:300]
                    # A1: reset ONLY the edited task to `redo` (if previously attempted/passed)
                    if prev_st in ("passed", "failed", "verify_failed", "aborted", "blocked_fatal") or prev_attempts > 0:
                        old_t["status"] = "redo"
                        old_t["is_bugfix"] = True
                        old_t["paused_branch"] = False
                        old_t["stagnated"] = False
                        old_t["last_error"] = ""
                    # Soft-flag downstream passed dependents with `needs_review`
                    flagged = 0
                    for down_id in _collect_downstream_ids(tasks, tid):
                        dt = next((x for x in tasks if str(x.get("id") or "") == down_id), None)
                        if dt and str(dt.get("status") or "").lower() == "passed":
                            dt["needs_review"] = True
                            dt["review_reason"] = f"Upstream '{tid}' modified in rev {new_rev}"
                            flagged += 1
                    op_summaries.append(f"~ edited {tid} ({len(diff)} field(s), {flagged} downstream flagged)")

                elif op == "discard":
                    tid = str(op_spec.get("task_id") or "").strip()
                    t_idx = next((i for i, t in enumerate(tasks) if str(t.get("id") or "") == tid), -1)
                    if t_idx < 0:
                        raise KeyError(f"discard: task '{tid}' not found")
                    old_t = tasks[t_idx]
                    old_t["status"] = "discarded"
                    old_t["change_type"] = "discarded"
                    old_t["archived_in_rev"] = new_rev
                    old_t["discard_reason"] = str(op_spec.get("reason") or "Discarded in plan update")[:300]
                    old_t["paused_branch"] = False
                    _archive_checks_for(tid)
                    rewire_to = [str(x).strip() for x in (op_spec.get("rewire_to") or []) if str(x).strip()]
                    for t in tasks:
                        if str(t.get("id") or "") == tid:
                            continue
                        deps = [str(d).strip() for d in (t.get("depends_on") or []) if str(d).strip()]
                        if tid in deps:
                            rebuilt: list[str] = []
                            for d in deps:
                                if d == tid:
                                    rebuilt.extend(rewire_to)
                                else:
                                    rebuilt.append(d)
                            t["depends_on"] = list(dict.fromkeys(rebuilt))
                    op_summaries.append(f"- discarded {tid}")

                elif op in ("replace", "split"):
                    old_tid = str(op_spec.get("task_id") or "").strip()
                    old_idx = next((i for i, t in enumerate(tasks) if str(t.get("id") or "") == old_tid), -1)
                    if old_idx < 0:
                        raise KeyError(f"{op}: task '{old_tid}' not found")
                    old_t = tasks[old_idx]
                    raw_new_list = list(op_spec.get("new_tasks") or op_spec.get("subtasks") or [])
                    if op_spec.get("new_task") and not raw_new_list:
                        raw_new_list = [dict(op_spec["new_task"])]
                    if not raw_new_list:
                        raise ValueError(f"{op}: requires at least one new task in `new_tasks`/`subtasks`")
                    old_deps = [str(d).strip() for d in (old_t.get("depends_on") or []) if str(d).strip()]
                    old_phase = str(old_t.get("phase_id") or "")
                    old_role = str(old_t.get("role") or "coding")
                    old_eps = list(old_t.get("assigned_endpoints") or [])
                    id_remap: dict[str, str] = {}
                    norm_new: list[dict[str, Any]] = []
                    used_local = {str(t.get("id") or "") for t in tasks}
                    for idx_n, raw_n in enumerate(raw_new_list):
                        cand = str(raw_n.get("id") or "").strip()
                        if not cand:
                            cand = f"{old_tid}_r2" if len(raw_new_list) == 1 else f"{old_tid}_{chr(ord('a') + idx_n)}"
                        orig_cand = cand
                        n_try = 1
                        while cand in used_local:
                            cand = f"{orig_cand}_{n_try}"
                            n_try += 1
                        used_local.add(cand)
                        if raw_n.get("id"):
                            id_remap[str(raw_n["id"]).strip()] = cand
                        r_copy = dict(raw_n)
                        r_copy["id"] = cand
                        if not r_copy.get("assigned_endpoints") and not r_copy.get("assigned_endpoint"):
                            r_copy["assigned_endpoints"] = list(old_eps)
                        nt = self._normalize_new_task(r_copy, default_id=cand, fallback_phase=old_phase, fallback_role=old_role)
                        nt["replan_source_task"] = old_tid
                        nt["added_in_rev"] = new_rev
                        if op == "split":
                            nt["parent_task_id"] = old_tid
                            nt["is_subtask"] = True
                            nt["change_type"] = "subtask"
                        else:
                            nt["replaces"] = [old_tid]
                            nt["change_type"] = "replacement"
                        norm_new.append(nt)

                    new_id_set = {nt["id"] for nt in norm_new}
                    for nt in norm_new:
                        remapped = [id_remap.get(d, d) for d in nt["depends_on"] if id_remap.get(d, d) != nt["id"]]
                        if not any(d in new_id_set for d in remapped):
                            remapped = list(dict.fromkeys(old_deps + remapped))
                        nt["depends_on"] = list(dict.fromkeys(d for d in remapped if d != nt["id"]))
                    depended_int = {d for nt in norm_new for d in nt["depends_on"] if d in new_id_set}
                    leaf_ids = [nt["id"] for nt in norm_new if nt["id"] not in depended_int] or [norm_new[-1]["id"]]

                    if op == "split":
                        old_t["status"] = "split"
                        old_t["change_type"] = "split"
                        old_t["split_into"] = [nt["id"] for nt in norm_new]
                    else:
                        old_t["status"] = "superseded"
                        old_t["change_type"] = "superseded"
                        old_t["replaced_by"] = [nt["id"] for nt in norm_new]
                    old_t["archived_in_rev"] = new_rev
                    old_t["discard_reason"] = str(op_spec.get("reason") or f"{op.title()} in rev {new_rev}")[:300]
                    old_t["paused_branch"] = False

                    # Splice new boxes immediately after the preserved old task
                    tasks = tasks[:old_idx + 1] + norm_new + tasks[old_idx + 1:]

                    # Rewire downstream tasks
                    for t in tasks:
                        if t["id"] in new_id_set or t["id"] == old_tid:
                            continue
                        deps = [str(d).strip() for d in (t.get("depends_on") or []) if str(d).strip()]
                        if old_tid in deps:
                            rebuilt: list[str] = []
                            for d in deps:
                                if d == old_tid:
                                    rebuilt.extend(leaf_ids)
                                else:
                                    rebuilt.append(d)
                            t["depends_on"] = list(dict.fromkeys(rebuilt))

                    new_cids: list[str] = []
                    for nt in norm_new:
                        nc = _make_check(nt)
                        checks.append(nc)
                        new_cids.append(nc["id"])
                    _archive_checks_for(old_tid, phase_add_cids=new_cids, target_phase=old_phase)
                    op_summaries.append(f"{'÷ split' if op == 'split' else '⇄ replaced'} {old_tid} → {[nt['id'] for nt in norm_new]}")
                else:
                    raise ValueError(f"Unsupported plan update op '{op}' (use add/edit/discard/replace/split)")

            plan["tasks"] = tasks
            plan["checklist"] = checks
            plan["phases"] = phases
            change_log.append({
                "rev": new_rev,
                "timestamp": time.time(),
                "author": str(author or ""),
                "summary": summary or "; ".join(op_summaries),
                "ops": op_summaries,
            })
            plan["change_log"] = change_log[-100:]
            plan["status"] = "planned"
            plan["updated_at"] = time.time()
            # Refresh phase gates
            if phases:
                gates = compute_phase_gate_status(plan)
                for p in phases:
                    p["gate_status"] = gates.get(str(p.get("id") or ""), "pending")
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def load_plan(self) -> dict[str, Any]:
        return load_json_safe(self.plan_path, {})

    def set_task_assignment(
        self,
        task_id: str,
        endpoint: str,
        retry_budget: int | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        """Live inline reassignment for one task (plus optional editable retry_budget & priority)."""
        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            ep = str(endpoint or "").strip()
            ep_base = ep.split(":", 1)[0].strip().lower()
            for t in plan.get("tasks", []):
                if str(t.get("id") or "") == task_id:
                    prev_ep = ((t.get("assigned_endpoints") or [""])[0]).split(":", 1)[0].strip().lower()
                    t["assigned_endpoints"] = [ep] if ep else []
                    if ep_base and ep_base not in ("deepseek", "deepseek-dgx", "nemotron", "nvidia", "openai", "codex", "agy-cli", "antigravity", "agy"):
                        t["assigned_node"] = ep
                    if retry_budget is not None:
                        t["retry_budget"] = max(0, min(50, int(retry_budget)))
                    if priority is not None:
                        t["priority"] = max(1, min(99, int(priority)))
                    elif ep and ep_base != prev_ep:
                        # Auto-assign next priority slot when sharing an endpoint with other active tasks
                        peers = [
                            other for other in plan.get("tasks", [])
                            if str(other.get("id") or "") != task_id
                            and str(other.get("status") or "pending").lower() != "passed"
                            and ((other.get("assigned_endpoints") or [""])[0]).split(":", 1)[0].strip().lower() == ep_base
                        ]
                        if peers:
                            # Ensure existing peers without explicit priority get P1..Pk
                            for idx_p, peer in enumerate(peers, 1):
                                if not peer.get("priority"):
                                    peer["priority"] = idx_p
                            max_p = max(int(peer.get("priority") or 0) for peer in peers)
                            t["priority"] = min(99, max_p + 1)
                    if ep and t.get("paused_branch"):
                        t["paused_branch"] = False
                        t["stagnated"] = False
                        t["status"] = "pending"
                    break
            plan["updated_at"] = time.time()
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def set_check_assignment(self, check_id: str, endpoint: str) -> dict[str, Any]:
        """Live inline reassignment for one verification check gate."""
        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            ep = str(endpoint or "").strip()
            for c in plan.get("checklist", []):
                if str(c.get("id") or "") == check_id:
                    c["assigned_endpoints"] = [ep] if ep else []
                    break
            plan["updated_at"] = time.time()
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def update_task(self, task_id: str, **updates: Any) -> dict[str, Any]:
        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for t in plan.get("tasks", []):
                if t.get("id") == task_id:
                    t.update(updates)
                    break
            plan["updated_at"] = time.time()
            active_tasks = [t for t in plan.get("tasks", []) if not is_archived_task(t)]
            all_done = bool(active_tasks) and all(
                t.get("status") in _DONE_STATUSES
                for t in active_tasks
            )
            if all_done:
                plan["status"] = "executed"
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def _save_assignments_locked(
        self,
        assignments: dict[str, list[str]],
        selected_task_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        plan = self.load_plan()
        if not plan:
            raise FileNotFoundError(f"No active plan at {self.plan_path}")
        for t in plan.get("tasks", []):
            tid = str(t.get("id") or "")
            if tid in assignments:
                eps = [str(e).strip() for e in (assignments[tid] or []) if str(e).strip()]
                t["assigned_endpoints"] = list(dict.fromkeys(eps))[:1]
        if selected_task_ids is not None:
            valid_ids = {str(t.get("id") or "") for t in plan.get("tasks", [])}
            plan["selected_task_ids"] = [str(x) for x in selected_task_ids if str(x) in valid_ids]
        plan["updated_at"] = time.time()
        atomic_write_json(self.plan_path, plan)
        self._sync_status_md(plan)
        return plan

    def save_assignments(
        self,
        assignments: dict[str, list[str]],
        selected_task_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Persist user drag-and-drop endpoint assignments and optional partial-batch selection."""
        with _PLAN_LOCK, file_lock(self.plan_path):
            return self._save_assignments_locked(assignments, selected_task_ids)

    def pending_tasks(self) -> list[dict[str, Any]]:
        plan = self.load_plan()
        return [t for t in plan.get("tasks", []) if t.get("status") not in _DONE_STATUSES]

    def save_checklist_assignments(
        self,
        assignments: dict[str, list[str]],
        selected_check_ids: list[str] | None = None,
        recovery_actions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Persist user endpoint assignments, recovery action (recheck/fix/redo), and check subset."""
        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for c in plan.get("checklist", []):
                cid = str(c.get("id") or "")
                if cid in assignments:
                    eps = [str(e).strip() for e in (assignments[cid] or []) if str(e).strip()]
                    c["assigned_endpoints"] = list(dict.fromkeys(eps))
                if recovery_actions and cid in recovery_actions:
                    act = str(recovery_actions[cid]).strip().lower()
                    if act in ("recheck", "fix", "redo"):
                        c["recovery_action"] = act
            if selected_check_ids is not None:
                valid_ids = {str(c.get("id") or "") for c in plan.get("checklist", [])}
                plan["selected_check_ids"] = [str(x) for x in selected_check_ids if str(x) in valid_ids]
            plan["updated_at"] = time.time()
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def replace_task_with_subtasks(
        self,
        old_task_id: str,
        new_tasks: list[dict[str, Any]],
        new_checks: list[dict[str, Any]] | None = None,
        replan_summary: str = "",
        replan_endpoint: str = "",
        auto_replanned: bool = False,
        auto_replan_reason: str = "",
    ) -> dict[str, Any]:
        """Replace a failed task with 1 optimized task or N smaller interdependent subtasks,
        rewiring upstream/downstream `depends_on` edges and phase gate checks seamlessly.
        """
        from mcp_server.verify_report import default_retry_budget

        if not new_tasks:
            raise ValueError("new_tasks must contain at least one replacement task")

        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            self._snapshot_plan_locked(
                plan,
                reason="auto_replan" if auto_replanned else "manual_replan",
                summary=replan_summary or f"{'Split' if len(new_tasks) > 1 else 'Replaced'} {old_task_id}",
            )
            new_rev = int(plan.get("revision") or 1)
            tasks = list(plan.get("tasks") or [])
            old_idx = next((i for i, t in enumerate(tasks) if str(t.get("id") or "") == old_task_id), -1)
            if old_idx < 0:
                raise KeyError(f"Task '{old_task_id}' not found in plan")
            old_task = tasks[old_idx]
            old_deps = [str(d).strip() for d in (old_task.get("depends_on") or []) if str(d).strip()]
            old_phase = str(old_task.get("phase_id") or "")
            old_role = str(old_task.get("role") or "coding")
            old_eps = list(old_task.get("assigned_endpoints") or [])
            existing_other_ids = {str(t.get("id") or "") for t in tasks}

            # Assign clean, collision-free IDs to replacement tasks
            id_remap: dict[str, str] = {}
            used_ids = set(existing_other_ids)
            norm_new: list[dict[str, Any]] = []
            for idx, raw_t in enumerate(new_tasks):
                cand = str(raw_t.get("id") or "").strip()
                if not cand:
                    cand = old_task_id if len(new_tasks) == 1 else f"{old_task_id}{chr(ord('a') + idx)}"
                if cand in used_ids:
                    suffix = idx + 1
                    while f"{old_task_id}_r{suffix}" in used_ids:
                        suffix += 1
                    cand = f"{old_task_id}_r{suffix}"
                if raw_t.get("id"):
                    id_remap[str(raw_t["id"]).strip()] = cand
                used_ids.add(cand)

                cx = str(raw_t.get("complexity") or old_task.get("complexity") or "medium").lower()
                rb = int(raw_t.get("retry_budget")) if raw_t.get("retry_budget") is not None else default_retry_budget(cx)
                raw_ep_single = str(raw_t.get("assigned_endpoint") or "").strip()
                if raw_ep_single.lower() in ("antigravity", "agy"):
                    raw_ep_single = "agy-cli"
                rec_eps = list(raw_t.get("assigned_endpoints") or ([] if not raw_ep_single else [raw_ep_single]))
                rec_eps = [str(e).strip() for e in rec_eps if str(e).strip()][:1]
                nt: dict[str, Any] = {
                    "id": cand,
                    "title": str(raw_t.get("title") or f"{old_task.get('title', old_task_id)} ({idx + 1})"),
                    "instruction": str(raw_t.get("instruction") or old_task.get("instruction") or ""),
                    "role": str(raw_t.get("role") or old_role).lower(),
                    "skills_needed": list(raw_t.get("skills_needed") or old_task.get("skills_needed") or []),
                    "target_files": list(raw_t.get("target_files") or old_task.get("target_files") or []),
                    "context_files": list(raw_t.get("context_files") or old_task.get("context_files") or []),
                    "verify_cmd": str(raw_t.get("verify_cmd") or old_task.get("verify_cmd") or ""),
                    "assigned_node": str(raw_t.get("assigned_node") or old_task.get("assigned_node") or "auto"),
                    "assigned_endpoints": rec_eps or list(old_eps),
                    "endpoint_reason": str(raw_t.get("endpoint_reason") or "")[:200],
                    "preferred_model": str(raw_t.get("preferred_model") or old_task.get("preferred_model") or ""),
                    "complexity": cx,
                    "depends_on": [str(d).strip() for d in (raw_t.get("depends_on") or []) if str(d).strip()],
                    "phase_id": old_phase,
                    "status": "pending",
                    "last_worker": "",
                    "last_error": "",
                    "attempts": 0,
                    "retry_budget": max(1, min(50, rb)),
                    "bug_count": 0,
                    "bug_history": [],
                    "stagnated": False,
                    "paused_branch": False,
                    "replan_source_task": old_task_id,
                    "replan_depth": int(old_task.get("replan_depth") or 0) + 1,
                    "auto_replanned": bool(auto_replanned),
                    "auto_replan_reason": str(auto_replan_reason or "")[:240],
                    "replan_note": str(replan_summary or "")[:400],
                    "replan_by": str(replan_endpoint or ""),
                    "scrap_count": int(old_task.get("scrap_count") or 0),
                    "scrap_report_path": str(old_task.get("scrap_report_path") or ""),
                }
                nt["required_mcps"] = detect_required_mcps(nt)
                nt["missing_mcps"] = []
                norm_new.append(nt)

            new_id_set = {t["id"] for t in norm_new}
            # Remap internal depends_on references and inherit old_deps on root subtask(s)
            for nt in norm_new:
                remapped = [id_remap.get(d, d) for d in nt["depends_on"] if id_remap.get(d, d) != nt["id"]]
                has_internal_dep = any(d in new_id_set for d in remapped)
                if not has_internal_dep:
                    remapped = list(dict.fromkeys(old_deps + remapped))
                nt["depends_on"] = list(dict.fromkeys(d for d in remapped if d != nt["id"]))

            # Identify leaf replacement task(s) so downstream tasks rewire cleanly
            depended_internal = {d for nt in norm_new for d in nt["depends_on"] if d in new_id_set}
            leaf_ids = [nt["id"] for nt in norm_new if nt["id"] not in depended_internal] or [norm_new[-1]["id"]]

            is_split = len(norm_new) > 1
            for nt in norm_new:
                nt["parent_task_id"] = old_task_id if is_split else ""
                nt["is_subtask"] = is_split
                nt["replaces"] = [] if is_split else [old_task_id]
                nt["change_type"] = "subtask" if is_split else "replacement"
                nt["added_in_rev"] = new_rev

            # Preserve the old task inline as lineage history instead of deleting it
            archived_old = dict(old_task)
            if is_split:
                archived_old["status"] = "split"
                archived_old["change_type"] = "split"
                archived_old["split_into"] = [nt["id"] for nt in norm_new]
            else:
                archived_old["status"] = "superseded"
                archived_old["change_type"] = "superseded"
                archived_old["replaced_by"] = [nt["id"] for nt in norm_new]
            archived_old["discard_reason"] = str(replan_summary or auto_replan_reason or "Replanned")[:300]
            archived_old["archived_in_rev"] = new_rev
            archived_old["paused_branch"] = False

            # Keep old task card right before its replacement(s)/subtask(s)
            updated_tasks = tasks[:old_idx] + [archived_old] + norm_new + tasks[old_idx + 1:]

            # Rewire every downstream task that depended on old_task_id
            for t in updated_tasks:
                if t["id"] in new_id_set:
                    continue
                deps = [str(d).strip() for d in (t.get("depends_on") or []) if str(d).strip()]
                if old_task_id in deps:
                    rebuilt: list[str] = []
                    for d in deps:
                        if d == old_task_id:
                            rebuilt.extend(leaf_ids)
                        else:
                            rebuilt.append(d)
                    t["depends_on"] = list(dict.fromkeys(rebuilt))

            plan["tasks"] = updated_tasks

            # Archive old checklist items instead of deleting them; remove from active phase gates
            old_checks = list(plan.get("checklist") or [])
            removed_cids = {str(c.get("id") or "") for c in old_checks if str(c.get("task_id") or "") == old_task_id}
            kept_checks: list[dict[str, Any]] = []
            for c in old_checks:
                if str(c.get("task_id") or "") == old_task_id:
                    ac = dict(c)
                    ac["status"] = "archived"
                    kept_checks.append(ac)
                else:
                    kept_checks.append(c)
            existing_cids = {str(c.get("id") or "") for c in kept_checks}

            added_checks: list[dict[str, Any]] = []
            raw_checks = list(new_checks or [])
            if not raw_checks:
                for nt in norm_new:
                    raw_checks.append({
                        "id": f"chk_{nt['id']}",
                        "description": f"Verify {nt['title']}",
                        "verify_cmd": nt.get("verify_cmd") or "",
                        "task_id": nt["id"],
                    })
            for idx_c, rc in enumerate(raw_checks):
                cid = str(rc.get("id") or f"chk_{old_task_id}_{idx_c + 1}").strip()
                while cid in existing_cids:
                    cid = f"{cid}_r"
                existing_cids.add(cid)
                raw_tid = str(rc.get("task_id") or "").strip()
                mapped_tid = id_remap.get(raw_tid, raw_tid)
                if mapped_tid not in new_id_set:
                    mapped_tid = norm_new[min(idx_c, len(norm_new) - 1)]["id"]
                added_checks.append({
                    "id": cid,
                    "description": str(rc.get("description") or f"Verify {mapped_tid}"),
                    "verify_cmd": str(rc.get("verify_cmd") or ""),
                    "task_id": mapped_tid,
                    "phase_id": old_phase,
                    "assigned_endpoints": [],
                    "recovery_action": "recheck",
                    "status": "pending",
                    "evidence": "",
                })
            plan["checklist"] = kept_checks + added_checks

            added_cids = [c["id"] for c in added_checks]
            for p in plan.get("phases") or []:
                gids = [str(g) for g in (p.get("gate_check_ids") or []) if str(g) not in removed_cids]
                if str(p.get("id") or "") == old_phase:
                    gids.extend(added_cids)
                p["gate_check_ids"] = list(dict.fromkeys(gids))

            plan["status"] = "planned"
            plan["updated_at"] = time.time()
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def update_checklist_item(self, check_id: str, status: str, evidence: str = "") -> dict[str, Any]:
        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for c in plan.get("checklist", []):
                if c.get("id") == check_id:
                    c["status"] = status
                    c["evidence"] = evidence[:800]
                    break
            plan["updated_at"] = time.time()
            tasks_list = [t for t in plan.get("tasks", []) if not is_archived_task(t)]
            checks = [c for c in plan.get("checklist", []) if str(c.get("status") or "").lower() != "archived"]
            all_tasks_passed = bool(tasks_list) and all(str(t.get("status") or "").lower() == "passed" for t in tasks_list)
            if checks and all(c.get("status") == "passed" for c in checks) and all_tasks_passed:
                plan["status"] = "verified"
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def refresh_phase_gates(self) -> dict[str, Any]:
        """Atomically recompute phase gate_status under _PLAN_LOCK + cross-process flock."""
        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            if not plan or not plan.get("phases"):
                return plan
            gates = compute_phase_gate_status(plan)
            changed = False
            for p in plan["phases"]:
                pid = str(p.get("id") or "")
                ng = gates.get(pid, "pending")
                if p.get("gate_status") != ng:
                    p["gate_status"] = ng
                    changed = True
            if changed:
                plan["updated_at"] = time.time()
                atomic_write_json(self.plan_path, plan)
                self._sync_status_md(plan)
            return plan

    def reset_task_for_redo(self, task_id: str, new_endpoints: list[str] | None = None) -> dict[str, Any]:
        """Reset a task to pending so another user-selected endpoint/model can redo it."""
        with _PLAN_LOCK, file_lock(self.plan_path):
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for t in plan.get("tasks", []):
                if str(t.get("id") or "") == task_id:
                    t["status"] = "pending"
                    t["is_bugfix"] = True
                    t["last_error"] = ""
                    t["paused_branch"] = False
                    t["stagnated"] = False
                    t["terminated_reason"] = ""
                    t["diagnosis_alert"] = ""
                    t["diagnosis_category"] = ""
                    t["diagnosis_action"] = ""
                    t["diagnosis_summary"] = ""
                    t["same_error_streak"] = 0
                    t["missing_mcps"] = []
                    t["error_type"] = ""
                    t["stage"] = "Queued for redo"
                    t["progress_pct"] = 0
                    t["attempts"] = int(t.get("attempts") or 0)
                    if new_endpoints is not None:
                        t["assigned_endpoints"] = list(dict.fromkeys(str(e).strip() for e in new_endpoints if str(e).strip()))[:1]
                    break
            sel = list(plan.get("selected_task_ids") or [])
            if task_id not in sel:
                sel.append(task_id)
            plan["selected_task_ids"] = sel
            plan["status"] = "planned"
            plan["updated_at"] = time.time()
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan
