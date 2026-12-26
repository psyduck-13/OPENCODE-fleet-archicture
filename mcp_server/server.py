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
import threading
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.app_launcher import ensure_domain_app, probe_all_domains
from orchestrator.fleet_client import FleetClient, opencode_active_context
from orchestrator.state import FleetStateStore
from mcp_server.executor import FleetExecutor
from mcp_server.planner import PlanStore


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


def _execute_batch(args: dict[str, Any], client: FleetClient, executor: FleetExecutor) -> dict[str, Any]:
    ws = _default_ws(args)
    store = PlanStore(ws)
    plan = store.load_plan()
    if not plan:
        return {"ok": False, "error": f"No plan found at {store.plan_path}"}

    want_ids = set(str(x) for x in (args.get("task_ids") or []))
    pending = [
        t for t in plan.get("tasks", [])
        if (t.get("id") in want_ids if want_ids else t.get("status") not in ("passed",))
    ]
    if not pending:
        return {"ok": True, "total": 0, "passed": 0, "failed": 0, "escalated": 0, "elapsed_s": 0.0, "results": []}

    client.store.set_mode("auto-execute" if _is_fast_mode(client) else "execute")
    nodes = client.get_all_nodes()
    eligible = [
        n for n in nodes
        if n.get("online") and n.get("enabled_by_user")
        and not (n.get("agent_online") and not n.get("orchestrator_control_enabled", True))
    ]
    if not eligible:
        return {"ok": False, "error": "No online, enabled, unlocked worker nodes available."}

    max_retries = int(args.get("max_retries", 2))

    queue_lock = threading.Lock()
    queue_items = list(pending)
    results: list[dict[str, Any]] = []
    results_lock = threading.Lock()
    t_batch0 = time.monotonic()

    def _pop_for_node(node_id: str) -> dict[str, Any] | None:
        with queue_lock:
            if not queue_items:
                return None
            # Prefer a task explicitly assigned to this node; otherwise steal next queued task
            for idx, item in enumerate(queue_items):
                assigned = str(item.get("assigned_node") or "auto")
                if assigned == node_id:
                    return queue_items.pop(idx)
            return queue_items.pop(0)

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

    threads = [threading.Thread(target=_worker, args=(n,), daemon=True) for n in eligible]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    passed = sum(1 for r in results if r["status"] == "passed")
    escalated = sum(1 for r in results if r["status"] == "escalate_to_master")
    failed = len(results) - passed - escalated
    return {
        "ok": failed == 0,
        "total": len(results),
        "passed": passed,
        "escalated": escalated,
        "failed": failed,
        "nodes_used": [n.get("id") for n in eligible],
        "elapsed_s": round(time.monotonic() - t_batch0, 2),
        "results": sorted(results, key=lambda r: r["task_id"]),
    }


def handle_tool_call(name: str, args: dict[str, Any], client: FleetClient, executor: FleetExecutor) -> dict[str, Any]:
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
        client.store.update(
            active_mode="auto-plan" if _is_fast_mode(client) else "plan",
            active_plan_path=str(store.plan_path),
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
        for item in plan.get("checklist", []):
            cmd = str(item.get("verify_cmd") or "").strip()
            if not cmd:
                results.append({"id": item["id"], "description": item["description"], "status": "manual_review", "evidence": "No verify_cmd provided"})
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
            results.append({"id": item["id"], "description": item["description"], "status": st, "evidence": out})
        all_ok = all(r["status"] in ("passed", "manual_review") for r in results)
        return {"ok": all_ok, "checklist_results": results, "plan_status": store.load_plan().get("status")}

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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
