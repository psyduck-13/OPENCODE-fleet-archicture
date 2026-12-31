"""Structured Plan & Verification Checklist store (.fleet/plan.json) for Fleet v2."""
from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

from orchestrator.state import atomic_write_json, load_json_safe
from mcp_server.status_report import write_status_report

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
            p_tasks = [t for t in tasks if str(t.get("phase_id") or "") == pid]
            if not p_tasks:
                out[pid] = "pending"
            else:
                t_sts = [str(t.get("status") or "pending").lower() for t in p_tasks]
                if any(s in ("failed", "error", "verify_failed", "missing_files", "aborted") for s in t_sts):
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
    ) -> dict[str, Any]:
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
            norm_tasks.append({
                "id": str(t.get("id") or f"task-{idx + 1}"),
                "title": str(t.get("title") or t.get("instruction", "")[:60]),
                "instruction": str(t.get("instruction") or ""),
                "complexity": str(t.get("complexity") or "medium"),
                "phase_id": str(t.get("phase_id") or "").strip(),
                "role": role,
                "skills_needed": skills,
                "depends_on": depends_on,
                "assigned_endpoints": endpoints,
                "assigned_node": str(t.get("assigned_node") or "auto"),
                "preferred_model": str(t.get("preferred_model") or ""),
                "target_files": list(t.get("target_files") or []),
                "context_files": list(t.get("context_files") or []),
                "verify_cmd": str(t.get("verify_cmd") or ""),
                "status": "pending",
                "attempts": 0,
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
            "selected_task_ids": [],
            "selected_check_ids": [],
        }
        atomic_write_json(self.plan_path, plan)
        self._sync_status_md(plan)
        return plan

    def load_plan(self) -> dict[str, Any]:
        return load_json_safe(self.plan_path, {})

    def update_task(self, task_id: str, **updates: Any) -> dict[str, Any]:
        with _PLAN_LOCK:
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for t in plan.get("tasks", []):
                if t.get("id") == task_id:
                    t.update(updates)
                    break
            plan["updated_at"] = time.time()
            all_done = all(
                t.get("status") in ("passed", "escalate_to_master", "escalated_to_master")
                for t in plan.get("tasks", [])
            )
            if all_done and plan.get("tasks"):
                plan["status"] = "executed"
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def save_assignments(
        self,
        assignments: dict[str, list[str]],
        selected_task_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Persist user drag-and-drop endpoint assignments and optional partial-batch selection."""
        with _PLAN_LOCK:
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
        with _PLAN_LOCK:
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

    def reset_task_for_redo(self, task_id: str, new_endpoints: list[str] | None = None) -> dict[str, Any]:
        """Reset a task to pending so another user-selected endpoint/model can redo it."""
        with _PLAN_LOCK:
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for t in plan.get("tasks", []):
                if str(t.get("id") or "") == task_id:
                    t["status"] = "pending"
                    t["is_bugfix"] = True
                    t["last_error"] = ""
                    t["attempts"] = int(t.get("attempts") or 0)
                    if new_endpoints is not None:
                        t["assigned_endpoints"] = list(dict.fromkeys(str(e).strip() for e in new_endpoints if str(e).strip()))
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

    def update_checklist_item(self, check_id: str, status: str, evidence: str = "") -> dict[str, Any]:
        with _PLAN_LOCK:
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for c in plan.get("checklist", []):
                if c.get("id") == check_id:
                    c["status"] = status
                    c["evidence"] = evidence[:800]
                    break
            plan["updated_at"] = time.time()
            checks = plan.get("checklist", [])
            if checks and all(c.get("status") == "passed" for c in checks):
                plan["status"] = "verified"
            atomic_write_json(self.plan_path, plan)
            self._sync_status_md(plan)
            return plan

    def save_assignments(
        self,
        assignments: dict[str, list[str]],
        selected_task_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Persist user drag-and-drop endpoint assignments and optional partial-batch selection."""
        with _PLAN_LOCK:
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
        with _PLAN_LOCK:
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

    def reset_task_for_redo(self, task_id: str, new_endpoints: list[str] | None = None) -> dict[str, Any]:
        """Reset a task to pending so another user-selected endpoint/model can redo it."""
        with _PLAN_LOCK:
            plan = self.load_plan()
            if not plan:
                raise FileNotFoundError(f"No active plan at {self.plan_path}")
            for t in plan.get("tasks", []):
                if str(t.get("id") or "") == task_id:
                    t["status"] = "pending"
                    t["is_bugfix"] = True
                    t["last_error"] = ""
                    t["attempts"] = int(t.get("attempts") or 0)
                    if new_endpoints is not None:
                        t["assigned_endpoints"] = list(dict.fromkeys(str(e).strip() for e in new_endpoints if str(e).strip()))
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
