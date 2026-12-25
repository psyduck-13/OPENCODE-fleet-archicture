"""Structured Plan & Verification Checklist store (.fleet/plan.json) for Fleet v2."""
from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

from orchestrator.state import atomic_write_json, load_json_safe

_PLAN_LOCK = threading.Lock()


class PlanStore:
    """Persists the task graph created in Planning Mode and verified in Execution/Analysis modes."""

    def __init__(self, workspace_dir: str | Path):
        self.workspace = Path(workspace_dir).resolve()
        self.plan_path = self.workspace / ".fleet" / "plan.json"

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
            norm_tasks.append({
                "id": str(t.get("id") or f"task-{idx + 1}"),
                "title": str(t.get("title") or t.get("instruction", "")[:60]),
                "instruction": str(t.get("instruction") or ""),
                "complexity": str(t.get("complexity") or "medium"),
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
                    "status": "pending",
                    "evidence": "",
                })
            else:
                norm_checks.append({
                    "id": str(c.get("id") or f"chk-{idx + 1}"),
                    "description": str(c.get("description") or ""),
                    "verify_cmd": str(c.get("verify_cmd") or ""),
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
        }
        atomic_write_json(self.plan_path, plan)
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
            all_done = all(t.get("status") in ("passed", "escalated_to_master") for t in plan.get("tasks", []))
            if all_done and plan.get("tasks"):
                plan["status"] = "executed"
            atomic_write_json(self.plan_path, plan)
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
            return plan
