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
                    "assigned_endpoints": eps,
                    "last_endpoint": str(c.get("last_endpoint") or ""),
                    "recovery_action": str(c.get("recovery_action") or "recheck"),
                    "status": "pending",
                    "evidence": "",
                })

        plan = {
            "version": 2,
            "title": str(title or "Untitled Fleet Plan"),
            "summary": str(summary or ""),
            "master": master,
            "status": "planned",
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
