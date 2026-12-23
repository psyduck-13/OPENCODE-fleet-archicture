#!/usr/bin/env python3
"""Stdio MCP (Model Context Protocol) server exposing the 4-laptop ZeroTier local LLM fleet
to OpenCode (governed by NVIDIA Nemotron, ChatGPT/OpenAI, or any cloud model)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

# Ensure project root is importable when launched directly by OpenCode from any cwd
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from local_fleet_mcp import __version__
from local_fleet_mcp.fleet_engine import LocalFleetEngine


TOOLS: list[dict[str, Any]] = [
    {
        "name": "fleet_status",
        "description": (
            "Check live health, ZeroTier VPN reachability, loaded models, and parallel capacity "
            "of all 4 local LLM laptops (ASUS Ollama, Lenovo i7 Vulkan, Lenovo GPU 2 Vulkan, Lenovo i9 CPU). "
            "Call this first before dispatching work."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "fleet_dispatch_parallel",
        "description": (
            "Distribute N independent coding/documentation tasks across ALL online ZeroTier local LLMs using a "
            "dynamic work-stealing queue (one worker thread per laptop: Lenovo i7, Lenovo GPU 2, Lenovo i9, ASUS). "
            "The instant any laptop finishes a task it immediately pulls the next one, so all 3 Lenovos and ASUS "
            "stay 100% continuously active with zero idle gaps. "
            "IMPORTANT: Pass ALL small subtasks (<= 6-8 context_files / ~25 KB each) in ONE single call instead of "
            "4 giant 40-file tasks or small 4-task waves — the work-stealing queue automatically load-balances across all laptops. "
            "For READ-ONLY codebase parsing/analysis, put the source files in 'context_files', set task_type='scout', and OMIT 'target_files' "
            "(overlapping context_files are allowed). For WRITING code/docs, put source files in 'context_files' and give each task unique output paths in 'target_files'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {
                    "type": "string",
                    "description": "Absolute path to project directory (defaults to current OpenCode working directory).",
                },
                "auto_apply": {
                    "type": "boolean",
                    "description": "If true, atomically write verified passing files into workspace_dir. Default false (stage for review).",
                },
                "max_local_retries": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 3,
                    "description": "Local retry budget per task across different local models before reporting failure (default 2).",
                },
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            "task_id": {"type": "string"},
                            "instruction": {"type": "string", "description": "Complete implementation/parsing contract, interfaces, and edge cases (aliases: prompt, description)."},
                            "prompt": {"type": "string", "description": "Alias for instruction."},
                            "description": {"type": "string", "description": "Alias for instruction."},
                            "target_files": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Unique output file paths this task will CREATE/EDIT (must be disjoint across tasks). OMIT for read-only parsing/analysis tasks.",
                            },
                            "output_files": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Alias for target_files.",
                            },
                            "context_files": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Read-only source files to inspect/analyze (overlapping across tasks is allowed).",
                            },
                            "files": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Alias for context_files (when task_type is scout/explore/review/analysis) or target_files.",
                            },
                            "task_type": {
                                "type": "string",
                                "enum": ["implementation", "debug", "refactor", "test", "docs", "algorithm", "specialist", "quick_edit", "scout", "explore", "review", "analysis"],
                            },
                            "verify_cmd": {
                                "type": "string",
                                "description": "Optional shell verification command (e.g. 'python3 -m pytest tests/test_x.py') run locally inside an isolated copy.",
                            },
                            "preferred_worker": {
                                "type": "string",
                                "enum": ["i7", "gpu2", "i9", "gpt-oss", "gemma", "devstral"],
                            },
                        },
                    },
                },
            },
            "required": ["tasks"],
        },
    },
    {
        "name": "fleet_run_task",
        "description": (
            "Execute a single coding, debugging, refactoring, or test-writing task on the optimal idle local LLM "
            "with an automated local verify-and-retry loop. Saves cloud API tokens by offloading code generation."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["instruction", "target_files"],
            "properties": {
                "instruction": {"type": "string"},
                "target_files": {"type": "array", "items": {"type": "string"}},
                "context_files": {"type": "array", "items": {"type": "string"}},
                "workspace_dir": {"type": "string"},
                "task_type": {
                    "type": "string",
                    "enum": ["implementation", "debug", "refactor", "test", "docs", "algorithm", "specialist", "quick_edit"],
                },
                "verify_cmd": {"type": "string"},
                "preferred_worker": {"type": "string", "enum": ["i7", "gpu2", "i9", "gpt-oss", "gemma", "devstral"]},
                "max_local_retries": {"type": "integer", "minimum": 0, "maximum": 3},
                "auto_apply": {"type": "boolean"},
            },
        },
    },
    {
        "name": "fleet_race_solve",
        "description": (
            "Best-of-N parallel racing for hard bugs or complex algorithms: sends the exact same task to up to 3-4 "
            "different local laptops simultaneously, runs verify_cmd on every candidate, and returns/applies the first passing fix."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["instruction", "target_files", "verify_cmd"],
            "properties": {
                "instruction": {"type": "string"},
                "target_files": {"type": "array", "items": {"type": "string"}},
                "context_files": {"type": "array", "items": {"type": "string"}},
                "verify_cmd": {"type": "string", "description": "Required test/check command used to select the winning solution."},
                "workspace_dir": {"type": "string"},
                "task_type": {"type": "string"},
                "auto_apply": {"type": "boolean"},
                "max_racers": {"type": "integer", "minimum": 1, "maximum": 4},
            },
        },
    },
    {
        "name": "fleet_local_scout",
        "description": (
            "Cheap read-only codebase reconnaissance using a fast local LLM (e.g. gemma4:12b / qwen36-35b) "
            "to summarize files, extract interfaces, or locate bugs so the cloud governor does not spend tokens reading large files."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["query", "files"],
            "properties": {
                "query": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "workspace_dir": {"type": "string"},
                "preferred_worker": {"type": "string", "enum": ["gemma", "gpt-oss", "i7", "gpu2", "i9", "devstral"]},
            },
        },
    },
    {
        "name": "fleet_apply_result",
        "description": (
            "Atomically apply staged files from a previous fleet_run_task / fleet_dispatch_parallel / fleet_race_solve call "
            "after reviewing its compact diff."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["run_id", "task_id"],
            "properties": {
                "run_id": {"type": "string"},
                "task_id": {"type": "string"},
                "workspace_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "fleet_control_node",
        "description": (
            "Start or stop a local LLM laptop service over verified SSH/systemctl if fleet_status reports a node is stopped."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["slot", "action"],
            "properties": {
                "slot": {"type": "string", "enum": ["asus", "i7", "i9", "gpu2"]},
                "action": {"type": "string", "enum": ["start", "stop"]},
            },
        },
    },
]


class MCPServer:
    def __init__(self, engine: LocalFleetEngine | None = None):
        self.engine = engine or LocalFleetEngine()

    def handle_request(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            proto = params.get("protocolVersion") or "2024-11-05"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "local-fleet", "version": __version__},
                },
            }

        if method in ("notifications/initialized", "notifications/cancelled"):
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            try:
                output = self._dispatch_tool(name, args)
                is_err = output.get("status") in ("error", "no_workers")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(output, indent=2, ensure_ascii=False)}],
                        "isError": is_err,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"status": "error", "error": str(exc)})}],
                        "isError": True,
                    },
                }

        if req_id is not None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return None

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        cwd = str(args.get("workspace_dir") or os.getcwd())
        if name == "fleet_status":
            return self.engine.fleet_status()
        if name == "fleet_dispatch_parallel":
            return self.engine.dispatch_parallel(
                tasks=list(args.get("tasks") or []),
                workspace_dir=cwd,
                auto_apply=bool(args.get("auto_apply", False)),
                max_local_retries=int(args.get("max_local_retries", 2)),
            )
        if name == "fleet_run_task":
            norm = {
                "instruction": args.get("instruction") or args.get("prompt") or args.get("description") or "",
                "target_files": args.get("target_files") or args.get("output_files") or [],
                "context_files": args.get("context_files") or args.get("input_files"),
            }
            if isinstance(norm["target_files"], str):
                norm["target_files"] = [norm["target_files"]]
            return self.engine.run_task(
                instruction=str(norm["instruction"]),
                workspace_dir=cwd,
                target_files=list(norm["target_files"]),
                context_files=norm["context_files"],
                task_type=str(args.get("task_type") or "implementation"),
                verify_cmd=args.get("verify_cmd"),
                preferred_worker=args.get("preferred_worker"),
                max_local_retries=int(args.get("max_local_retries", 2)),
                auto_apply=bool(args.get("auto_apply", False)),
            )
        if name == "fleet_race_solve":
            return self.engine.race_solve(
                instruction=str(args["instruction"]),
                workspace_dir=cwd,
                target_files=list(args["target_files"]),
                verify_cmd=str(args["verify_cmd"]),
                context_files=args.get("context_files"),
                task_type=str(args.get("task_type") or "debug"),
                auto_apply=bool(args.get("auto_apply", True)),
                max_racers=int(args.get("max_racers", 3)),
            )
        if name == "fleet_local_scout":
            return self.engine.local_scout(
                query=str(args["query"]),
                files=list(args["files"]),
                workspace_dir=cwd,
                preferred_worker=args.get("preferred_worker"),
            )
        if name == "fleet_apply_result":
            return self.engine.apply_result(
                run_id=str(args["run_id"]),
                task_id=str(args["task_id"]),
                workspace_dir=cwd,
            )
        if name == "fleet_control_node":
            return self.engine.control_node(
                slot=str(args["slot"]),
                action=str(args["action"]),
            )
        return {"status": "error", "error": f"Unknown tool: {name}"}


def _read_message(stream) -> tuple[dict[str, Any] | None, bool]:
    """Read either newline-delimited JSON-RPC or Content-Length framed JSON-RPC."""
    while True:
        line = stream.readline()
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            # Consume remaining headers until blank line
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(length)
            return json.loads(body.decode("utf-8")), True
        return json.loads(stripped.decode("utf-8")), False


def _write_message(stream, payload: dict[str, Any], framed: bool) -> None:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if framed:
        header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        stream.write(header + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def main() -> int:
    server = MCPServer()
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            msg, framed = _read_message(stdin)
        except Exception as exc:
            print(f"[local-fleet-mcp] parse error: {exc}", file=sys.stderr, flush=True)
            continue
        if msg is None:
            return 0
        reply = server.handle_request(msg)
        if reply is not None:
            _write_message(stdout, reply, framed)


if __name__ == "__main__":
    raise SystemExit(main())
