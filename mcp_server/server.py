#!/usr/bin/env python3
"""Zero-dependency stdio MCP server for OpenCode Fleet v2.

Supports all 3 modes:
  - Planning Mode  (`fleet-plan`):    fleet_get_master, fleet_get_nodes, fleet_save_plan
  - Execution Mode (`fleet-execute`): fleet_get_plan, fleet_execute_task, fleet_set_node_model, fleet_node_service
  - Analysis Mode  (`fleet-analyze`): fleet_get_plan, fleet_verify_checklist
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.app_launcher import ensure_domain_app, probe_all_domains
from orchestrator.fleet_client import FleetClient, opencode_active_context
from orchestrator.state import FleetStateStore, load_masters_config
from mcp_server.antigravity_bridge import AntigravityBridge, sdk_status
from mcp_server.executor import (
    FleetExecutor,
    _atomic_write_text,
    _build_context_blobs,
    _get_workspace_lock,
    _run_verify,
    _validate_rel_path,
    extract_files,
)
from mcp_server.history_log import get_history_summary, recommend_endpoints, record_outcome
from mcp_server.planner import PlanStore
from mcp_server.status_report import render_status_markdown, write_status_report


TOOLS: list[dict[str, Any]] = [
    {
        "name": "fleet_get_master",
        "description": "Return the currently selected Master model toggled in the Orchestrator Widget (deepseek / nemotron / openai) and its live usage.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "fleet_get_nodes",
        "description": "Return all configured ZeroTier devices with live online status, Orchestrator Usage toggle, node-owner control lock, Ollama status, installed & loaded models, CPU/GPU/RAM metrics, and current user.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "fleet_node_service",
        "description": "Start or stop Ollama on an orchestrator-enabled worker node.",
        "inputSchema": {
            "type": "object",
            "required": ["node_id", "action"],
            "properties": {
                "node_id": {"type": "string"},
                "action": {"type": "string", "enum": ["start", "stop"]},
                "model": {"type": "string"},
            },
        },
    },
    {
        "name": "fleet_set_node_model",
        "description": "Switch/load a specific downloaded Ollama model on a worker node (unloads prior model first).",
        "inputSchema": {
            "type": "object",
            "required": ["node_id", "model"],
            "properties": {
                "node_id": {"type": "string"},
                "model": {"type": "string"},
            },
        },
    },
    {
        "name": "fleet_save_plan",
        "description": "Save a structured task breakdown and verification checklist created in Planning Mode to .fleet/plan.json.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "tasks", "checklist"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                            "instruction": {"type": "string"},
                            "complexity": {"type": "string", "enum": ["low", "medium", "high"]},
                            "role": {"type": "string", "enum": ["coding", "graphics", "math", "research", "analyzer", "cad", "pcb", "general"]},
                            "skills_needed": {"type": "array", "items": {"type": "string"}},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                            "assigned_endpoints": {"type": "array", "items": {"type": "string"}},
                            "assigned_node": {"type": "string"},
                            "preferred_model": {"type": "string"},
                            "target_files": {"type": "array", "items": {"type": "string"}},
                            "context_files": {"type": "array", "items": {"type": "string"}},
                            "verify_cmd": {"type": "string"},
                        },
                    },
                },
                "checklist": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "description": {"type": "string"},
                            "verify_cmd": {"type": "string"},
                            "task_id": {"type": "string"},
                            "assigned_endpoints": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "fleet_get_plan",
        "description": "Read the active task breakdown and verification checklist from .fleet/plan.json.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace_dir": {"type": "string"}},
        },
    },
    {
        "name": "fleet_execute_task",
        "description": "Execute a coding task on an enabled online Ollama node with automatic verify -> feedback-retry -> switch-model -> escalate-to-master loop.",
        "inputSchema": {
            "type": "object",
            "required": ["instruction", "target_files"],
            "properties": {
                "task_id": {"type": "string"},
                "instruction": {"type": "string"},
                "workspace_dir": {"type": "string"},
                "target_files": {"type": "array", "items": {"type": "string"}},
                "context_files": {"type": "array", "items": {"type": "string"}},
                "verify_cmd": {"type": "string"},
                "preferred_node": {"type": "string"},
                "preferred_model": {"type": "string"},
                "max_retries": {"type": "integer", "minimum": 0, "maximum": 5},
                "auto_apply": {"type": "boolean"},
            },
        },
    },
    {
        "name": "fleet_verify_checklist",
        "description": "Run verification commands for every item in .fleet/plan.json checklist during Analysis Mode and record pass/fail evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace_dir": {"type": "string"}},
        },
    },
    {
        "name": "fleet_execute_batch",
        "description": "Execute all pending tasks in .fleet/plan.json using a dynamic work-stealing queue across ALL online, enabled, unlocked Ollama nodes in parallel. As soon as any node finishes and becomes idle, it immediately pulls the next queued task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_ids": {"type": "array", "items": {"type": "string"}},
                "max_retries": {"type": "integer"},
            },
        },
    },
    {
        "name": "fleet_set_phase",
        "description": "Update the live phase badge shown on the Orchestrator Widget and Topology Graph during Fast-Loop mode (auto-plan / auto-execute / auto-verify).",
        "inputSchema": {
            "type": "object",
            "required": ["phase"],
            "properties": {
                "phase": {"type": "string", "enum": ["auto-plan", "auto-execute", "auto-verify"]},
            },
        },
    },
    {
        "name": "fleet_get_domains",
        "description": "Return the user's active work-type toggles from the Orchestrator Widget (coding / cad / blender / pcb) along with each local MCP app's live status and RPC socket health.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "fleet_ensure_app",
        "description": "Ensure the local GUI application for an enabled domain (cad=FreeCAD, blender=Blender, pcb=KiCad) is launched on the ASUS orchestrator.",
        "inputSchema": {
            "type": "object",
            "required": ["domain"],
            "properties": {
                "domain": {"type": "string", "enum": ["coding", "cad", "blender", "pcb"]},
            },
        },
    },
    {
        "name": "fleet_smoke_test",
        "description": "Run a fast 1-file end-to-end smoke test against online, enabled, unlocked worker nodes (or one node_id) verifying ===FILE:=== formatting and disk write.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "node_id": {"type": "string"},
                "model": {"type": "string"},
                "timeout_s": {"type": "integer", "minimum": 10, "maximum": 120},
            },
        },
    },
    {
        "name": "fleet_escalate_antigravity",
        "description": "Escalate a failed or complex coding task to Google Antigravity via the authenticated `agy -p` CLI (uses your Google AI Pro subscription; keeps auth inside `agy` with quota cooldown) or optional `google-antigravity` SDK fallback. Applies verified files atomically.",
        "inputSchema": {
            "type": "object",
            "required": ["instruction", "target_files"],
            "properties": {
                "task_id": {"type": "string"},
                "instruction": {"type": "string"},
                "workspace_dir": {"type": "string"},
                "target_files": {"type": "array", "items": {"type": "string"}},
                "context_files": {"type": "array", "items": {"type": "string"}},
                "verify_cmd": {"type": "string"},
                "last_error": {"type": "string"},
                "auto_apply": {"type": "boolean"},
                "timeout_s": {"type": "number", "minimum": 5, "maximum": 600},
            },
        },
    },
    {
        "name": "fleet_antigravity_status",
        "description": "Check whether the Antigravity bridge is ready (`agy` CLI binary, quota cooldown, and optional SDK/GEMINI_API_KEY fallback status).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "fleet_get_history",
        "description": "Return continuous task/check performance history (success rate, failure rate, avg latency, efficiency score) per role/endpoint/model, plus top recommendations for a role.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "available_endpoints": {"type": "array", "items": {"type": "string"}},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 10},
            },
        },
    },
    {
        "name": "fleet_status_report",
        "description": "Refresh and return the live `.fleet/STATUS.md` report containing the complete plan, task tags (ONGOING, CORRECTLY COMPLETED, PARTIALLY COMPLETED (HAS BUGS), RETRY, BUG FIX with tries), and analysis report (VERIFIED, VALIDATION FAILED).",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace_dir": {"type": "string"}},
        },
    },
    {
        "name": "fleet_open_assign_chooser",
        "description": "Trigger the Fleet-Control Tasks vs. Checklist Assignment Chooser Popup for the active `.fleet/plan.json` (used by `fleet-assign` mode).",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace_dir": {"type": "string"}},
        },
    },
]


def _is_fast_mode(client: FleetClient) -> bool:
    cur = str(client.store.read().get("active_mode") or "")
    if cur.startswith("auto-"):
        return True
    try:
        return "fast" in str(opencode_active_context().get("agent") or "").lower()
    except Exception:
        return False


def _default_ws(args: dict[str, Any]) -> str:
    return str(args.get("workspace_dir") or os.getcwd())


def _dispatch_openai_peer(task: dict[str, Any], endpoint_id: str, ws: str) -> dict[str, Any]:
    """Execute a task directly via an OpenAI-compatible peer configured in masters.json."""
    masters_cfg = load_masters_config().get("masters", {})
    info = masters_cfg.get(endpoint_id) or {}
    base_url = str(info.get("base_url") or "").rstrip("/")
    model = str(info.get("model") or endpoint_id)
    api_key = str(info.get("api_key") or "").strip()
    if not api_key:
        env_map = {"nemotron": "NVIDIA_API_KEY", "openai": "OPENAI_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
        api_key = os.environ.get(env_map.get(endpoint_id, ""), "").strip()
    if not base_url or not api_key:
        return {
            "status": "dispatch_pending",
            "model": model,
            "error": f"No direct API key/base_url for peer '{endpoint_id}' — run it directly via that endpoint.",
        }

    workspace = Path(ws).resolve()
    try:
        clean_targets = [_validate_rel_path(p, workspace) for p in (task.get("target_files") or [])]
        clean_context = [_validate_rel_path(p, workspace) for p in (task.get("context_files") or [])]
    except ValueError as exc:
        return {"status": "error", "model": model, "error": str(exc)}

    blobs = _build_context_blobs(workspace, clean_targets, clean_context)
    sys_msg = (
        "You are a precise software engineering peer. Output ONLY complete file contents using:\n"
        "===FILE: relative/path===\n<content>\n===END_FILE==="
    )
    user_msg = (
        f"TASK:\n{task.get('instruction', '')}\n\n"
        f"TARGET FILES: {', '.join(clean_targets)}\n\n"
        + ("CONTEXT FILES:\n" + "\n\n".join(blobs) if blobs else "")
    )
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
        "temperature": 0.15,
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        choices = data.get("choices") or []
        raw = str((choices[0].get("message") or {}).get("content", "")) if choices else ""
    except Exception as exc:
        return {"status": "error", "model": model, "error": f"{type(exc).__name__}: {exc}"}

    extracted = extract_files(raw, clean_targets)
    generated = {p: extracted[p] for p in clean_targets if p in extracted}
    missing = [p for p in clean_targets if p not in generated]
    if missing:
        return {"status": "missing_files", "model": model, "error": f"Missing target file blocks: {', '.join(missing)}"}

    with _get_workspace_lock(workspace):
        ok, verify_out = _run_verify(workspace, generated, str(task.get("verify_cmd") or ""))
        if ok:
            for rel, content in generated.items():
                _atomic_write_text(workspace / rel, content)
    return {
        "status": "passed" if ok else "verify_failed",
        "model": model,
        "error": "" if ok else verify_out[:300],
    }


def _execute_batch(args: dict[str, Any], client: FleetClient, executor: FleetExecutor) -> dict[str, Any]:
    ws = _default_ws(args)
    store = PlanStore(ws)
    plan = store.load_plan()
    if not plan:
        return {"ok": False, "error": f"No plan found at {store.plan_path}"}

    want_ids = set(str(x) for x in (args.get("task_ids") or plan.get("selected_task_ids") or []))
    pending = [
        t for t in plan.get("tasks", [])
        if (t.get("id") in want_ids if want_ids else t.get("status") not in ("passed",))
    ]
    if not pending:
        return {"ok": True, "total": 0, "passed": 0, "passed_by_worker": 0, "failed": 0, "escalated": 0, "remaining_pending_ids": [], "elapsed_s": 0.0, "results": []}

    client.store.set_mode("auto-execute" if _is_fast_mode(client) else "execute")
    nodes = client.get_all_nodes()
    eligible = [
        n for n in nodes
        if n.get("online") and n.get("enabled_by_user")
        and not (n.get("agent_online") and not n.get("orchestrator_control_enabled", True))
    ]

    max_retries = int(args.get("max_retries", 2))
    cloud_masters = {"deepseek", "nemotron", "openai"}
    agy_aliases = {"antigravity", "agy-cli", "agy"}
    ag_bridge = AntigravityBridge()

    # Pre-route tasks explicitly assigned ONLY to Antigravity or Cloud Masters
    results: list[dict[str, Any]] = []
    results_lock = threading.Lock()
    t_batch0 = time.monotonic()
    ollama_queue: list[dict[str, Any]] = []
    agy_queue: list[dict[str, Any]] = []

    passed_ids = {str(t.get("id") or "") for t in plan.get("tasks", []) if str(t.get("status") or "").lower() == "passed"}

    for task in pending:
        tid = str(task.get("id") or "task")
        deps = [str(d).strip() for d in (task.get("depends_on") or []) if str(d).strip()]
        unmet = [d for d in deps if d not in passed_ids]
        if unmet:
            results.append({
                "task_id": tid,
                "node": "",
                "model": "",
                "status": "blocked_by_dependency",
                "elapsed_s": 0.0,
                "target_files": list(task.get("target_files") or []),
                "attempts": 0,
                "error": f"Unmet depends_on: {', '.join(unmet)}",
            })
            continue
        eps = [str(e).strip().lower() for e in (task.get("assigned_endpoints") or []) if str(e).strip()]
        if not eps:
            ollama_queue.append(task)
            continue
        has_ollama = any(e not in cloud_masters and e not in agy_aliases for e in eps)
        has_agy = any(e in agy_aliases for e in eps)
        has_cloud = any(e in cloud_masters for e in eps)
        if has_ollama:
            ollama_queue.append(task)
        elif has_agy:
            agy_queue.append(task)
        elif has_cloud:
            assigned_label = eps[0]
            t0 = time.monotonic()
            peer_res = _dispatch_openai_peer(task, assigned_label, ws)
            elapsed = round(time.monotonic() - t0, 2)
            st = str(peer_res.get("status") or "dispatch_pending")
            err = str(peer_res.get("error") or "")
            mdl = str(peer_res.get("model") or assigned_label)
            try:
                store.update_task(tid, status=st, last_worker=f"{assigned_label}:{mdl}".strip(":"), last_error=err[:400], attempts=1 if st != "dispatch_pending" else 0)
            except Exception:
                pass
            if st != "dispatch_pending":
                record_outcome(
                    phase="execute",
                    task_id=tid,
                    role=str(task.get("role") or "coding"),
                    skills_needed=list(task.get("skills_needed") or []),
                    endpoint=assigned_label,
                    model=mdl,
                    status=st,
                    elapsed_s=elapsed,
                    attempts=1,
                    error=err[:300] if st != "passed" else "",
                )
            results.append({
                "task_id": tid,
                "node": assigned_label,
                "model": mdl,
                "assigned_endpoint": assigned_label,
                "status": st,
                "elapsed_s": elapsed,
                "target_files": list(task.get("target_files") or []),
                "attempts": 1 if st != "dispatch_pending" else 0,
                "error": err[:300],
            })

    # Run any tasks assigned directly to Antigravity (agy-cli)
    for task in agy_queue:
        tid = str(task.get("id") or "task")
        t0 = time.monotonic()
        try:
            store.update_task(tid, status="running", last_worker="agy-cli")
        except Exception:
            pass
        try:
            client.store.update(active_tasks={"antigravity": tid})
        except Exception:
            pass
        try:
            res = ag_bridge.escalate_task(
                instruction=str(task.get("instruction") or ""),
                workspace_dir=ws,
                target_files=list(task.get("target_files") or []),
                context_files=list(task.get("context_files") or []),
                verify_cmd=str(task.get("verify_cmd") or ""),
                task_id=tid,
                auto_apply=True,
            )
        finally:
            try:
                client.store.update(active_tasks={"antigravity": ""})
            except Exception:
                pass
        elapsed = round(time.monotonic() - t0, 2)
        st = str(res.get("status") or "failed")
        try:
            store.update_task(tid, status=st, last_worker="agy-cli", last_error=str(res.get("error", ""))[:400] if st != "passed" else "")
        except Exception:
            pass
        record_outcome(
            phase="execute",
            task_id=tid,
            role=str(task.get("role") or "coding"),
            skills_needed=list(task.get("skills_needed") or []),
            endpoint="agy-cli",
            model="agy-cli",
            status=st,
            elapsed_s=elapsed,
            attempts=1,
            error=str(res.get("error", ""))[:300] if st != "passed" else "",
        )
        with results_lock:
            results.append({
                "task_id": tid,
                "node": "agy-cli",
                "model": "agy-cli",
                "status": st,
                "elapsed_s": elapsed,
                "target_files": list(task.get("target_files") or []),
                "attempts": 1,
                "error": str(res.get("error", ""))[:300] if st != "passed" else "",
            })

    if ollama_queue and not eligible:
        for task in ollama_queue:
            tid = str(task.get("id") or "task")
            results.append({
                "task_id": tid,
                "node": "",
                "model": "",
                "status": "escalate_to_master",
                "elapsed_s": 0.0,
                "target_files": list(task.get("target_files") or []),
                "attempts": 0,
                "error": "No online, enabled, unlocked worker nodes available.",
            })
        ollama_queue = []

    queue_lock = threading.Lock()
    queue_items = list(ollama_queue)

    def _pop_for_node(node_id: str) -> dict[str, Any] | None:
        with queue_lock:
            if not queue_items:
                return None
            # Prefer a task explicitly assigned to this node via assigned_endpoints or assigned_node
            for idx, item in enumerate(queue_items):
                eps = [str(e).strip() for e in (item.get("assigned_endpoints") or []) if str(e).strip()]
                if eps:
                    if node_id in eps:
                        return queue_items.pop(idx)
                    continue
                assigned = str(item.get("assigned_node") or "auto")
                if assigned == node_id:
                    return queue_items.pop(idx)
            # Only steal unassigned tasks (avoid hijacking a task pinned strictly to another node)
            for idx, item in enumerate(queue_items):
                eps = [str(e).strip() for e in (item.get("assigned_endpoints") or []) if str(e).strip()]
                if not eps:
                    return queue_items.pop(idx)
            return None

    def _worker(node: dict[str, Any]) -> None:
        nid = str(node.get("id") or "")
        while True:
            task = _pop_for_node(nid)
            if task is None:
                return
            tid = str(task.get("id") or "task")
            assigned = str(task.get("assigned_node") or "auto")
            pref_model = str(task.get("preferred_model") or "") if assigned in (nid, "auto", "") else ""
            t0 = time.monotonic()
            try:
                store.update_task(tid, status="running", last_worker=nid)
            except Exception:
                pass
            try:
                res = executor.execute_task(
                    instruction=str(task.get("instruction") or ""),
                    workspace_dir=ws,
                    target_files=list(task.get("target_files") or []),
                    context_files=list(task.get("context_files") or []),
                    verify_cmd=str(task.get("verify_cmd") or ""),
                    preferred_node=nid,
                    preferred_model=pref_model,
                    max_retries=max_retries,
                    auto_apply=True,
                    task_id=tid,
                    strict_node=True,
                )
            except Exception as exc:
                res = {"status": "failed", "node": nid, "model": pref_model, "last_error": str(exc)}
            elapsed = round(time.monotonic() - t0, 2)
            st = str(res.get("status") or "failed")
            worker_label = f"{res.get('node', nid)}:{res.get('model', '')}".strip(":")
            try:
                store.update_task(
                    tid,
                    status=st,
                    last_worker=worker_label,
                    last_error=str(res.get("last_error", res.get("reason", "")))[:400],
                    attempts=len(res.get("attempts") or []),
                )
            except Exception:
                pass
            record_outcome(
                phase="execute",
                task_id=tid,
                role=str(task.get("role") or "coding"),
                skills_needed=list(task.get("skills_needed") or []),
                endpoint=str(res.get("node", nid)),
                model=str(res.get("model", "")),
                status=st,
                elapsed_s=elapsed,
                attempts=len(res.get("attempts") or []),
                error=str(res.get("last_error", res.get("reason", "")))[:300] if st != "passed" else "",
            )
            with results_lock:
                results.append({
                    "task_id": tid,
                    "node": res.get("node", nid),
                    "model": res.get("model", ""),
                    "status": st,
                    "elapsed_s": elapsed,
                    "target_files": list(task.get("target_files") or []),
                    "attempts": len(res.get("attempts") or []),
                    "error": str(res.get("last_error", res.get("reason", "")))[:300] if st != "passed" else "",
                })

    threads = [threading.Thread(target=_worker, args=(n,), daemon=True) for n in eligible] if queue_items else []
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    passed = sum(1 for r in results if r["status"] == "passed")
    passed_by_worker = sum(1 for r in results if r["status"] == "passed" and r.get("node") != "agy-cli")
    escalated = sum(1 for r in results if r["status"] == "escalate_to_master")
    failed = len(results) - passed - escalated

    # Clear partial-batch selection and re-prompt popup if unassigned/pending tasks remain
    remaining_ids = [str(t.get("id") or "") for t in store.pending_tasks()]
    try:
        store.save_assignments({}, selected_task_ids=[])
    except Exception:
        pass
    if not _is_fast_mode(client):
        client.store.update(next_mode_hint="assign-chooser")
    return {
        "ok": failed == 0,
        "total": len(results),
        "passed": passed,
        "passed_by_worker": passed_by_worker,
        "escalated": escalated,
        "failed": failed,
        "remaining_pending_ids": remaining_ids,
        "nodes_used": [n.get("id") for n in eligible],
        "elapsed_s": round(time.monotonic() - t_batch0, 2),
        "results": sorted(results, key=lambda r: r["task_id"]),
    }


def _smoke_test(args: dict[str, Any], client: FleetClient, executor: FleetExecutor) -> dict[str, Any]:
    want_node = str(args.get("node_id") or "").strip()
    want_model = str(args.get("model") or "").strip()
    eligible = executor.eligible_nodes()
    if want_node:
        eligible = [n for n in eligible if n.get("id") == want_node or n.get("name") == want_node]
    if not eligible:
        return {"ok": False, "error": "No online, enabled, unlocked worker nodes available for smoke test.", "results": []}

    results: list[dict[str, Any]] = []
    for n in eligible:
        nid = str(n.get("id") or "")
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="fleet-smoke-") as td:
            res = executor.execute_task(
                instruction="Write the single line 'SMOKE_OK' to hello.txt.",
                workspace_dir=td,
                target_files=["hello.txt"],
                verify_cmd="",
                preferred_node=nid,
                preferred_model=want_model,
                max_retries=0,
                auto_apply=True,
                task_id=f"smoke-{nid}",
                strict_node=True,
            )
            wrote = (Path(td) / "hello.txt").is_file()
            content = (Path(td) / "hello.txt").read_text(encoding="utf-8", errors="replace").strip() if wrote else ""
            ok = res.get("status") == "passed" and wrote and "SMOKE_OK" in content
            results.append({
                "node": nid,
                "model": res.get("model", ""),
                "ok": ok,
                "elapsed_s": round(time.monotonic() - t0, 2),
                "status": res.get("status", "failed"),
                "wrote_file": wrote,
                "error": "" if ok else str(res.get("last_error", res.get("reason", "")))[:240],
            })
    return {
        "ok": all(r["ok"] for r in results),
        "tested": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "results": results,
    }


def handle_tool_call(
    name: str,
    args: dict[str, Any],
    client: FleetClient,
    executor: FleetExecutor,
    bridge: AntigravityBridge | None = None,
) -> dict[str, Any]:
    if name == "fleet_antigravity_status":
        return sdk_status()

    if name == "fleet_get_history":
        role = str(args.get("role") or "")
        out = get_history_summary(role=role)
        if role:
            out["recommendations"] = recommend_endpoints(
                role,
                available_endpoint_ids=args.get("available_endpoints"),
                top_k=int(args.get("top_k", 3)),
            )
        return out

    if name == "fleet_open_assign_chooser":
        ws = _default_ws(args)
        store = PlanStore(ws)
        plan = store.load_plan()
        if not plan:
            return {"ok": False, "error": f"No plan found at {store.plan_path}. Switch to fleet-plan first."}
        client.store.update(
            active_mode="assign",
            active_plan_path=str(store.plan_path),
            next_mode_hint="assign-chooser",
        )
        return {
            "ok": True,
            "plan_path": str(store.plan_path),
            "pending_tasks": len(store.pending_tasks()),
            "open_checks": sum(1 for c in plan.get("checklist", []) if str(c.get("status") or "").lower() != "passed"),
        }

    if name == "fleet_status_report":
        ws = _default_ws(args)
        store = PlanStore(ws)
        plan = store.load_plan()
        if not plan:
            return {"ok": False, "error": f"No active plan found at {store.plan_path}"}
        out_path = write_status_report(Path(ws), plan)
        return {"ok": True, "status_path": str(out_path), "markdown": render_status_markdown(plan)}

    if name == "fleet_escalate_antigravity":
        ws = _default_ws(args)
        ag_bridge = bridge or AntigravityBridge()
        res = ag_bridge.escalate_task(
            instruction=str(args["instruction"]),
            workspace_dir=ws,
            target_files=list(args["target_files"]),
            context_files=list(args.get("context_files") or []),
            verify_cmd=str(args.get("verify_cmd") or ""),
            last_error=str(args.get("last_error") or ""),
            task_id=str(args.get("task_id") or "escalated-task"),
            auto_apply=bool(args.get("auto_apply", True)),
            timeout_s=float(args.get("timeout_s", 180.0)),
        )
        tid = args.get("task_id")
        if tid and PlanStore(ws).plan_path.is_file():
            try:
                PlanStore(ws).update_task(
                    str(tid),
                    status=res.get("status", "failed"),
                    last_worker=str(res.get("provider") or "agy-cli"),
                    last_error=str(res.get("error", res.get("verify_output", "")))[:400] if res.get("status") != "passed" else "",
                )
            except Exception:
                pass
        return res

    if name == "fleet_smoke_test":
        return _smoke_test(args, client, executor)
    if name == "fleet_set_phase":
        phase = str(args.get("phase") or "auto-plan").lower()
        if phase not in ("auto-plan", "auto-execute", "auto-verify"):
            return {"ok": False, "error": f"Invalid phase: {phase}"}
        client.store.set_mode(phase)
        return {"ok": True, "phase": phase}

    if name == "fleet_get_domains":
        enabled_domains = client.store.read().get("enabled_domains") or {}
        return {"enabled_domains": enabled_domains, "domains": probe_all_domains(enabled_domains)}

    if name == "fleet_ensure_app":
        did = str(args.get("domain") or "").lower()
        enabled_domains = client.store.read().get("enabled_domains") or {}
        if did != "coding" and not enabled_domains.get(did, False):
            return {"ok": False, "domain": did, "error": f"Domain '{did}' is disabled in Orchestrator Widget."}
        return ensure_domain_app(did)

    if name == "fleet_get_master":
        return client.get_active_master()

    if name == "fleet_get_nodes":
        enabled_domains = client.store.read().get("enabled_domains") or {}
        return {
            "nodes": client.get_all_nodes(),
            "master": client.get_active_master().get("id"),
            "enabled_domains": enabled_domains,
        }

    if name == "fleet_node_service":
        return client.node_action(str(args["node_id"]), str(args["action"]), model=args.get("model"))

    if name == "fleet_set_node_model":
        return client.node_action(str(args["node_id"]), "switch_model", model=str(args["model"]))

    if name == "fleet_save_plan":
        ws = _default_ws(args)
        store = PlanStore(ws)
        master_id = client.get_active_master().get("id", "deepseek")
        plan = store.save_plan(
            title=str(args["title"]),
            summary=str(args.get("summary", "")),
            tasks=list(args.get("tasks", [])),
            checklist=list(args.get("checklist", [])),
            master=master_id,
        )
        is_fast = _is_fast_mode(client)
        client.store.update(
            active_mode="auto-plan" if is_fast else "plan",
            active_plan_path=str(store.plan_path),
            next_mode_hint="" if is_fast else "assign-chooser",
        )
        return {"ok": True, "plan_path": str(store.plan_path), "plan": plan}

    if name == "fleet_get_plan":
        store = PlanStore(_default_ws(args))
        return {"plan_path": str(store.plan_path), "plan": store.load_plan()}

    if name == "fleet_execute_batch":
        return _execute_batch(args, client, executor)

    if name == "fleet_execute_task":
        ws = _default_ws(args)
        client.store.set_mode("auto-execute" if _is_fast_mode(client) else "execute")
        res = executor.execute_task(
            instruction=str(args["instruction"]),
            workspace_dir=ws,
            target_files=list(args["target_files"]),
            context_files=list(args.get("context_files") or []),
            verify_cmd=str(args.get("verify_cmd") or ""),
            preferred_node=str(args.get("preferred_node") or ""),
            preferred_model=str(args.get("preferred_model") or ""),
            max_retries=int(args.get("max_retries", 2)),
            auto_apply=bool(args.get("auto_apply", True)),
            task_id=str(args.get("task_id") or "task"),
        )
        tid = args.get("task_id")
        if tid and PlanStore(ws).plan_path.is_file():
            try:
                PlanStore(ws).update_task(
                    str(tid),
                    status=res.get("status", "failed"),
                    last_worker=f"{res.get('node', '')}:{res.get('model', '')}".strip(":"),
                    last_error=res.get("last_error", res.get("reason", ""))[:400],
                    attempts=len(res.get("attempts") or []),
                )
            except Exception:
                pass
        return res

    if name == "fleet_verify_checklist":
        ws = _default_ws(args)
        client.store.set_mode("auto-verify" if _is_fast_mode(client) else "analyze")
        store = PlanStore(ws)
        plan = store.load_plan()
        if not plan:
            return {"ok": False, "error": f"No plan found at {store.plan_path}"}
        results = []
        want_checks = set(str(x) for x in (args.get("check_ids") or plan.get("selected_check_ids") or []))
        items = [c for c in plan.get("checklist", []) if (c.get("id") in want_checks if want_checks else True)]
        ag_bridge = AntigravityBridge()
        ag_bridge_ready = bool(sdk_status().get("available"))
        for item in items:
            cmd = str(item.get("verify_cmd") or "").strip()
            eps = [str(e).strip() for e in (item.get("assigned_endpoints") or []) if str(e).strip()]
            ep_label = ",".join(eps) if eps else "local"
            if not cmd:
                if ep_label == "agy-cli" and ag_bridge_ready:
                    review_res = ag_bridge.review_check(
                        description=str(item["description"]),
                        workspace_dir=ws,
                        check_id=str(item["id"]),
                        timeout_s=60.0,
                    )
                    ev = str(review_res.get("evidence") or "reviewed via agy-cli")[:600]
                    st = str(review_res.get("status") or "manual_review")
                    store.update_checklist_item(item["id"], st, ev)
                    record_outcome(
                        phase="analyze",
                        task_id=str(item.get("task_id") or item["id"]),
                        role="analyzer",
                        endpoint=ep_label,
                        model=ep_label,
                        status=st,
                        elapsed_s=float(review_res.get("elapsed_s") or 0.0),
                        attempts=1,
                        error=ev[:300] if st != "passed" else "",
                    )
                    results.append({"id": item["id"], "description": item["description"], "status": st, "verification_type": "agy-cli", "endpoint": ep_label, "evidence": ev})
                else:
                    results.append({"id": item["id"], "description": item["description"], "status": "manual_review", "verification_type": "manual_review", "endpoint": ep_label, "evidence": "No shell verify_cmd provided (manual review required)."})
                continue
            try:
                env = dict(os.environ)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                proc = subprocess.run(cmd, shell=True, cwd=ws, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
                st = "passed" if proc.returncode == 0 else "failed"
            except Exception as exc:
                st = "failed"
                out = str(exc)
            store.update_checklist_item(item["id"], st, out)
            record_outcome(
                phase="analyze",
                task_id=str(item.get("task_id") or item["id"]),
                role="analyzer",
                endpoint=ep_label,
                model=ep_label,
                status=st,
                elapsed_s=0.0,
                attempts=1,
                error=out[:300] if st != "passed" else "",
            )
            results.append({"id": item["id"], "description": item["description"], "status": st, "endpoint": ep_label, "evidence": out})
        all_ok = all(r["status"] in ("passed", "manual_review") for r in results)
        try:
            store.save_checklist_assignments({}, selected_check_ids=[])
        except Exception:
            pass
        rem_tasks = store.pending_tasks()
        open_checks = [c for c in store.load_plan().get("checklist", []) if str(c.get("status") or "").lower() != "passed"]
        if not all_ok or rem_tasks or open_checks:
            client.store.update(next_mode_hint="assign-chooser")
        else:
            client.store.update(next_mode_hint="")
        return {
            "ok": all_ok,
            "checklist_results": results,
            "remaining_pending_tasks": len(rem_tasks),
            "remaining_open_checks": len(open_checks),
            "plan_status": store.load_plan().get("status"),
        }

    return {"error": f"Unknown tool: {name}"}


_STDOUT_LOCK = threading.Lock()


def _write_msg(obj: dict[str, Any]) -> None:
    payload = json.dumps(obj) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(payload)
        sys.stdout.flush()


def _dispatch_tool_call(req_id: Any, name: str, arguments: dict[str, Any], client: FleetClient, executor: FleetExecutor) -> None:
    try:
        out = handle_tool_call(name, arguments, client, executor)
        _write_msg({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(out, indent=2)}],
                "isError": bool(out.get("error") and name not in ("fleet_execute_task", "fleet_execute_batch")),
            },
        })
    except Exception as exc:
        _write_msg({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                "isError": True,
            },
        })


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    store = FleetStateStore()
    client = FleetClient(state_store=store)
    executor = FleetExecutor(client)

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        method = req.get("method")
        req_id = req.get("id")
        if method == "initialize":
            _write_msg({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "fleet-v2", "version": "2.0.0"},
                    "capabilities": {"tools": {}},
                },
            })
        elif method == "tools/list":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "resources/list":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
        elif method == "prompts/list":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
        elif method == "ping":
            _write_msg({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/call":
            params = req.get("params") or {}
            name = str(params.get("name", ""))
            arguments = params.get("arguments") or {}
            threading.Thread(
                target=_dispatch_tool_call,
                args=(req_id, name, arguments, client, executor),
                daemon=True,
            ).start()
        elif req_id is not None:
            _write_msg({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
