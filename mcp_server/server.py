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
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.fleet_client import FleetClient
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
]


def _default_ws(args: dict[str, Any]) -> str:
    return str(args.get("workspace_dir") or os.getcwd())


def handle_tool_call(name: str, args: dict[str, Any], client: FleetClient, executor: FleetExecutor) -> dict[str, Any]:
    if name == "fleet_get_master":
        return client.get_active_master()

    if name == "fleet_get_nodes":
        return {"nodes": client.get_all_nodes(), "master": client.get_active_master().get("id")}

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
        client.store.update(active_mode="plan", active_plan_path=str(store.plan_path))
        return {"ok": True, "plan_path": str(store.plan_path), "plan": plan}

    if name == "fleet_get_plan":
        store = PlanStore(_default_ws(args))
        return {"plan_path": str(store.plan_path), "plan": store.load_plan()}

    if name == "fleet_execute_task":
        ws = _default_ws(args)
        client.store.set_mode("execute")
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
        client.store.set_mode("analyze")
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


def _write_msg(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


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
            try:
                out = handle_tool_call(name, arguments, client, executor)
                _write_msg({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(out, indent=2)}],
                        "isError": bool(out.get("error") and name != "fleet_execute_task"),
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
