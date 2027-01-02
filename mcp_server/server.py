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
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
from mcp_server.planner import PlanOverwriteGuardError, PlanStore, compute_phase_gate_status, compute_plan_counts, compute_task_waves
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
        "description": "Save a phase-structured task breakdown and verification checklist to .fleet/plan.json. ALWAYS score complexity (0-10): simple (0-2) -> 1 phase; moderate (3-5) -> 2 phases; complex (6-10) -> 3-5 phases. Each phase holds interdependent tasks (depends_on) and verification gate checks (gate_check_ids).",
        "inputSchema": {
            "type": "object",
            "required": ["title", "tasks", "checklist"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "complexity_score": {"type": "integer", "minimum": 0, "maximum": 10},
                "complexity_tier": {"type": "string", "enum": ["simple", "moderate", "complex"]},
                "phases": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                            "gate_check_ids": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "phase_id": {"type": "string"},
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
                "mode": {
                    "type": "string",
                    "enum": ["guard", "merge", "overwrite"],
                    "description": "Default 'guard' refuses to wipe an existing plan with progress; use 'merge' to keep untouched passed tasks or 'overwrite' (auto-backups to .fleet/revisions/).",
                },
                "checklist": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "phase_id": {"type": "string"},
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
    {
        "name": "fleet_analyze_plan",
        "description": "Planning Analysis Mode: compare `.fleet/plan.json` and the problem statement against the live Fleet Capability Manifest (installed CLI tools, enabled MCP domains, online endpoints, and per-skill CAPABILITIES.json CAN/CANNOT specs). Writes `.fleet/PLAN_ANALYSIS.md` and optionally auto-assigns optimal endpoints.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {"type": "string"},
                "endpoint_id": {"type": "string"},
                "use_llm": {"type": "boolean"},
                "auto_apply_refinements": {"type": "boolean"},
            },
        },
    },
    {
        "name": "fleet_raise_issue",
        "description": "Raise a structured blocker/request Issue in `.fleet/issues.json` for a task (missing datasheet/reference file, missing step/dependency, ambiguous prompt, disabled tool/MCP, or fatal conflict) so the user can resolve it without burning retries or triggering unnecessary replans.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {"type": "string"},
                "task_id": {"type": "string"},
                "type": {"type": "string"},
                "title": {"type": "string"},
                "needed": {"type": "string"},
                "severity": {"type": "string", "enum": ["blocker", "warning"]},
                "source": {"type": "string"},
                "default_suggestion": {"type": "string"},
                "evidence": {"type": "string"},
            },
            "required": ["task_id", "type", "title", "needed"],
        },
    },
    {
        "name": "fleet_resolve_issue",
        "description": "Resolve an open Issue in `.fleet/issues.json` with user-provided data, attached reference files, or `accept_default: true`, and optionally resume the paused task without discarding prior partial work.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {"type": "string"},
                "issue_id": {"type": "string"},
                "resolution": {"type": "string"},
                "attached_files": {"type": "array", "items": {"type": "string"}},
                "accept_default": {"type": "boolean"},
                "resume_task": {"type": "boolean"},
            },
            "required": ["issue_id"],
        },
    },
    {
        "name": "fleet_update_plan",
        "description": "Non-destructively update `.fleet/plan.json` via delta ops (`add`, `edit`, `discard`, `replace`, `split`). Auto-snapshots previous state to `.fleet/revisions/rev_XXXX.json`. Edited passed/attempted tasks reset to `redo` while downstream passed dependents get a soft `needs_review` flag; discarded/superseded/split tasks stay visible as lineage history.",
        "inputSchema": {
            "type": "object",
            "required": ["operations"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "summary": {"type": "string"},
                "operations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["op"],
                        "properties": {
                            "op": {"type": "string", "enum": ["add", "edit", "discard", "replace", "split"]},
                            "task_id": {"type": "string"},
                            "after_task_id": {"type": "string"},
                            "reason": {"type": "string"},
                            "task": {"type": "object"},
                            "changes": {"type": "object"},
                            "new_tasks": {"type": "array", "items": {"type": "object"}},
                            "subtasks": {"type": "array", "items": {"type": "object"}},
                            "rewire_to": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "fleet_plan_revisions",
        "description": "List or restore immutable plan snapshots from `.fleet/revisions/`. Restoring automatically backs up the current plan first.",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "workspace_dir": {"type": "string"},
                "action": {"type": "string", "enum": ["list", "restore"]},
                "rev": {"type": "integer", "minimum": 1},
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


def _find_opencode_bin() -> str | None:
    found = shutil.which("opencode")
    if found:
        return found
    for cand in (Path.home() / ".opencode" / "bin" / "opencode", Path.home() / ".local" / "bin" / "opencode"):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _dispatch_openai_peer(
    task: dict[str, Any],
    endpoint_id: str,
    ws: str,
    store: FleetStateStore | None = None,
    abort_evt: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute a task STRICTLY on the assigned cloud/peer endpoint.

    Uses direct HTTP `/chat/completions` when `base_url` + `api_key` are configured
    (e.g. local DeepSeek DGX proxy), and falls back to `opencode run -m <provider>/<model>`
    for OpenCode OAuth-backed providers (NVIDIA, OpenAI) — never redirecting to another endpoint.
    Streams live thinking/reasoning into `.fleet/thinking/<task_id>.log` when available.
    """
    from mcp_server.verify_report import append_thinking

    tid = str(task.get("id") or "task")
    masters_cfg = load_masters_config().get("masters", {})
    info = masters_cfg.get(endpoint_id) or {}
    base_url = str(info.get("base_url") or "").rstrip("/")
    provider = str(info.get("provider") or endpoint_id).strip()
    model = str(info.get("model") or endpoint_id).strip()
    effort = ""
    if store is not None:
        st_data = store.read()
        sel_m = str((st_data.get("selected_models") or {}).get(endpoint_id) or "").strip()
        if sel_m:
            model = sel_m
        sel_e = str((st_data.get("selected_efforts") or {}).get(endpoint_id) or "").strip().lower()
        if sel_e and sel_e != "default":
            effort = sel_e

    api_key = str(info.get("api_key") or "").strip()
    if not api_key:
        env_map = {"nemotron": "NVIDIA_API_KEY", "openai": "OPENAI_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
        api_key = os.environ.get(env_map.get(endpoint_id, ""), "").strip()

    workspace = Path(ws).resolve()
    try:
        clean_targets = [_validate_rel_path(p, workspace) for p in (task.get("target_files") or [])]
        clean_context = [_validate_rel_path(p, workspace) for p in (task.get("context_files") or [])]
    except ValueError as exc:
        return {"status": "error", "model": model, "transport": "none", "error": str(exc)}

    blobs = _build_context_blobs(workspace, clean_targets, clean_context)
    from mcp_server.issues import WORKER_ISSUE_PROMPT_INSTRUCTIONS
    sys_msg = (
        "You are a precise software engineering peer. Output ONLY complete file contents using:\n"
        "===FILE: relative/path===\n<content>\n===END_FILE===\n\n"
        + WORKER_ISSUE_PROMPT_INSTRUCTIONS
    )
    user_msg = (
        f"TASK:\n{task.get('instruction', '')}\n\n"
        f"TARGET FILES: {', '.join(clean_targets)}\n\n"
        + ("CONTEXT FILES:\n" + "\n\n".join(blobs) if blobs else "")
    )

    raw = ""
    transport = "http"
    if base_url and api_key:
        payload = json.dumps({
            "model": model,
            "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
            "temperature": 0.15,
            "stream": True,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        from mcp_server.executor import _record_node_tok_s
        content_parts: list[str] = []
        in_think = False
        t_http0 = time.monotonic()
        last_stat_ts = t_http0
        streamed_chars = 0
        reasoning_chars = 0
        finish_reason = ""
        comp_toks = 0
        line_buf = ""
        last_line_norm = ""
        same_line_streak = 0
        try:
            with opener.open(req, timeout=180) as resp:
                for raw_line in resp:
                    if abort_evt is not None and abort_evt.is_set():
                        append_thinking(workspace, tid, "\n[Abort requested by user — exiting stream gracefully]\n")
                        return {"status": "aborted", "model": model, "transport": "http", "error": "Aborted by user"}
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if line.startswith("data:"):
                        line = line[5:].strip()
                    if line == "[DONE]":
                        break
                    try:
                        chunk = json.loads(line)
                    except Exception:
                        continue
                    usage = chunk.get("usage") or {}
                    if usage.get("completion_tokens"):
                        comp_toks = int(usage["completion_tokens"])
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    fr = choices[0].get("finish_reason")
                    if fr:
                        finish_reason = str(fr).lower()
                    delta = choices[0].get("delta") or choices[0].get("message") or {}
                    rc = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if rc:
                        rc_s = str(rc)
                        streamed_chars += len(rc_s)
                        reasoning_chars += len(rc_s)
                        append_thinking(workspace, tid, rc_s)
                        line_buf += rc_s
                    c = delta.get("content") or ""
                    if c:
                        c_str = str(c)
                        content_parts.append(c_str)
                        streamed_chars += len(c_str)
                        line_buf += c_str
                        if "<think>" in c_str:
                            in_think = True
                        if in_think:
                            reasoning_chars += len(c_str)
                            append_thinking(workspace, tid, c_str)
                        if "</think>" in c_str:
                            in_think = False
                    # Repetition-loop circuit breaker (matches executor.py)
                    while "\n" in line_buf:
                        fln, line_buf = line_buf.split("\n", 1)
                        norm = fln.strip()
                        if len(norm) >= 8:
                            if norm == last_line_norm:
                                same_line_streak += 1
                                if same_line_streak >= 8:
                                    append_thinking(workspace, tid, f"\n[Repetition loop detected (×{same_line_streak}): {norm[:80]} — breaking stream early]\n")
                                    return {"status": "error", "model": model, "transport": "http", "error": f"Model entered repetition loop ({norm[:80]}) — terminated early"}
                            else:
                                last_line_norm = norm
                                same_line_streak = 1
                    if len(line_buf) > 4096:
                        line_buf = line_buf[-1024:]
                    now_m = time.monotonic()
                    if streamed_chars > 0 and (now_m - last_stat_ts) >= 1.2:
                        _record_node_tok_s(endpoint_id, model, max(comp_toks, max(1, streamed_chars // 4)), max(0.05, now_m - t_http0))
                        last_stat_ts = now_m
            raw = "".join(content_parts)
            final_toks = max(comp_toks, max(1, streamed_chars // 4)) if streamed_chars > 0 else comp_toks
            if final_toks > 0:
                _record_node_tok_s(endpoint_id, model, final_toks, max(0.05, time.monotonic() - t_http0))
            if finish_reason == "length" and "===FILE:" not in raw and reasoning_chars >= 4000:
                from mcp_server.executor import assess_context_truncation
                ctx_info = assess_context_truncation(workspace, clean_targets, clean_context)
                ctx_note = (
                    f" (context truncated/dropped: {', '.join(ctx_info['truncated_files'] + ctx_info['dropped_files'])})"
                    if ctx_info["truncated"] else ""
                )
                return {
                    "status": "reasoning_exhausted",
                    "model": model,
                    "transport": "http",
                    "error": (
                        f"REASONING_BUDGET_EXHAUSTED: finish_reason=length after {reasoning_chars} chars of thinking "
                        f"with zero ===FILE: blocks{ctx_note}"
                    ),
                }
        except Exception as exc:
            return {"status": "error", "model": model, "transport": "http", "error": f"{type(exc).__name__}: {exc}"}
    else:
        oc_bin = _find_opencode_bin()
        if not oc_bin:
            return {
                "status": "error",
                "model": model,
                "transport": "none",
                "error": f"No direct API key/base_url and `opencode` CLI not found for peer '{endpoint_id}'.",
            }
        # Some providers (e.g. NVIDIA) use namespaced model IDs like "nvidia/nemotron-..."
        # so OpenCode expects "<provider>/<model>" -> "nvidia/nvidia/nemotron-...".
        from orchestrator.state import sanitize_effort_for_model

        if model.startswith("opencode/") or model.startswith(f"{provider}/{provider}/"):
            base_model_ref = model
        else:
            base_model_ref = f"{provider}/{model}"
        safe_effort = sanitize_effort_for_model(endpoint_id, model, effort)
        model_ref = f"{base_model_ref}#{safe_effort}" if safe_effort else base_model_ref
        transport = "opencode-cli"
        from mcp_server.issues import FATAL_TYPES, WORKER_ISSUE_PROMPT_INSTRUCTIONS, parse_issue_block

        prompt = (
            f"{sys_msg}\nYou may either output complete ===FILE: relative/path=== ... ===END_FILE=== blocks "
            f"OR write/update the target files directly on disk.\n\n"
            f"{WORKER_ISSUE_PROMPT_INSTRUCTIONS}\n\n{user_msg}"
        )
        try:
            from mcp_server.executor import _record_node_tok_s
            from mcp_server.verify_report import stream_subprocess_lines

            def _run_opencode_once(mref: str) -> tuple[str, str, int, bool, bool]:
                append_thinking(workspace, tid, f"[{mref}] Invoking via opencode run...\n")
                proc = subprocess.Popen(
                    [oc_bin, "run", "--standalone", "-m", mref, "--archived", "--format", "default", prompt],
                    cwd=str(workspace),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=False,
                )
                t_oc0 = time.monotonic()
                oc_stat = {"chars": 0, "last_ts": t_oc0}

                def _on_oc_line(ln: str) -> None:
                    oc_stat["chars"] += len(ln)
                    now_m = time.monotonic()
                    if oc_stat["chars"] > 0 and (now_m - oc_stat["last_ts"]) >= 1.2:
                        _record_node_tok_s(endpoint_id, model, max(1, oc_stat["chars"] // 4), max(0.05, now_m - t_oc0))
                        oc_stat["last_ts"] = now_m
                    if not ln.startswith("===FILE:") and not ln.startswith("===END_FILE==="):
                        append_thinking(workspace, tid, ln)

                out_lines, aborted, t_out = stream_subprocess_lines(
                    proc, timeout_s=300.0, idle_timeout_s=180.0, abort_evt=abort_evt, on_line=_on_oc_line
                )
                if oc_stat["chars"] > 0:
                    _record_node_tok_s(endpoint_id, model, max(1, oc_stat["chars"] // 4), max(0.05, time.monotonic() - t_oc0))
                if aborted or t_out:
                    return "", "", -1, aborted, t_out
                err_bytes = proc.stderr.read() if proc.stderr else b""
                err_str = err_bytes.decode("utf-8", errors="replace") if isinstance(err_bytes, (bytes, bytearray)) else str(err_bytes)
                proc.wait(timeout=10)
                return "".join(out_lines), err_str, int(proc.returncode or 0), False, False

            # Snapshot target file hashes + original bytes before running agentic CLI (strictly symlink-safe)
            import hashlib as _hashlib
            ws_resolved = workspace.resolve()
            pre_hashes: dict[str, str | None] = {}
            pre_bytes: dict[str, bytes | None] = {}
            for rel in clean_targets:
                fp = workspace / rel
                if fp.is_symlink():
                    return {"status": "error", "model": model, "transport": transport, "error": f"Refusing symlink target: {rel}"}
                if fp.is_file() and fp.resolve().is_relative_to(ws_resolved):
                    raw_b = fp.read_bytes()
                    pre_hashes[rel] = _hashlib.sha256(raw_b).hexdigest()
                    pre_bytes[rel] = raw_b
                else:
                    pre_hashes[rel] = None
                    pre_bytes[rel] = None

            raw, err_out, rc, was_aborted, timed_out = _run_opencode_once(model_ref)
            # Runtime safety net: if an upstream provider dropped a variant/effort, retry once without #<effort>
            err_low = (err_out or "").lower()
            if not was_aborted and not timed_out and rc != 0 and not raw.strip() and "#" in model_ref and ("variant unavailable" in err_low or "conflicts with --effort" in err_low):
                append_thinking(workspace, tid, f"[Variant/effort unavailable for {model_ref} — retrying with {base_model_ref}]\n")
                model_ref = base_model_ref
                raw, err_out, rc, was_aborted, timed_out = _run_opencode_once(model_ref)

            if was_aborted:
                append_thinking(workspace, tid, "\n[Abort requested by user — terminated opencode run]\n")
                return {"status": "aborted", "model": model, "transport": transport, "error": "Aborted by user"}
            if timed_out:
                recovered_all = bool(clean_targets)
                for rel in clean_targets:
                    fp = workspace / rel
                    if fp.is_symlink() or not fp.is_file() or not fp.resolve().is_relative_to(ws_resolved) or fp.stat().st_size == 0:
                        recovered_all = False
                        break
                    cur_h = _hashlib.sha256(fp.read_bytes()).hexdigest()
                    if pre_hashes.get(rel) == cur_h:
                        recovered_all = False
                        break
                if recovered_all:
                    append_thinking(
                        workspace,
                        tid,
                        f"\n[Timed out (idle >90s or >300s cap) for {model_ref} — all {len(clean_targets)} target file(s) written on disk; proceeding to verify_cmd]\n",
                    )
                else:
                    append_thinking(workspace, tid, f"\n[Timed out (idle >90s or >300s cap) for {model_ref}]\n")
                    return {"status": "error", "model": model, "transport": transport, "error": f"opencode run timed out for {model_ref}"}
            if not timed_out and rc != 0 and not raw.strip():
                err_txt = (err_out or raw or f"exit {rc}").strip()[:300]
                return {"status": "error", "model": model, "transport": transport, "error": f"opencode run failed: {err_txt}"}
        except Exception as exc:
            return {"status": "error", "model": model, "transport": transport, "error": f"{type(exc).__name__}: {exc}"}

    extracted = extract_files(raw, clean_targets)
    generated: dict[str, str] = {}
    # For agentic CLIs, prefer target files actually written/modified on disk over
    # heuristic markdown-fence extraction (which can grab summary ```json examples!).
    if transport == "opencode-cli":
        import hashlib as _hashlib
        for rel in clean_targets:
            explicit_marker = f"===FILE: {rel}===" in raw or f"===FILE:{rel}===" in raw
            if explicit_marker and rel in extracted:
                generated[rel] = extracted[rel]
                continue
            fp = workspace / rel
            if not fp.is_symlink() and fp.is_file() and fp.resolve().is_relative_to(ws_resolved) and fp.stat().st_size > 0:
                cur_h = _hashlib.sha256(fp.read_bytes()).hexdigest()
                if pre_hashes.get(rel) != cur_h:
                    generated[rel] = fp.read_text(encoding="utf-8", errors="replace")
                    continue
            if rel in extracted:
                generated[rel] = extracted[rel]
    else:
        generated = {p: extracted[p] for p in clean_targets if p in extracted}
    missing = [p for p in clean_targets if p not in generated]
    try:
        from mcp_server.issues import FATAL_TYPES, parse_issue_block
        issue = parse_issue_block(raw)
    except Exception:
        issue = None
        FATAL_TYPES = frozenset({"FATAL_CONFLICT"})
    if issue is not None and (missing or not generated):
        if generated:
            with _get_workspace_lock(workspace):
                for rel, content in generated.items():
                    _atomic_write_text(workspace / rel, content)
        iss_status = "blocked_fatal" if issue["type"] in FATAL_TYPES else "needs_input"
        return {
            "status": iss_status,
            "model": model,
            "transport": transport,
            "issue": issue,
            "partial_files": sorted(generated.keys()),
            "error_type": issue["type"],
            "error": f"[{issue['type']}] {issue['title']} — Needed: {issue['needed']}",
        }
    if missing:
        # Fast 1-shot formatting retry on HTTP endpoints when ===FILE:=== delimiters were omitted
        if transport == "http" and base_url and api_key and not (abort_evt is not None and abort_evt.is_set()):
            retry_hint = (
                f"FORMAT ERROR: Your previous response omitted required ===FILE: ...=== delimiters for: "
                f"{', '.join(missing)}. Output ONLY the complete file(s) using exact markers:\n"
                + "\n".join(f"===FILE: {p}===\n<complete content>\n===END_FILE===" for p in missing)
            )
            try:
                append_thinking(workspace, tid, f"[Format retry once for missing markers: {', '.join(missing)}]\n")
                r_payload = json.dumps({
                    "model": model,
                    "messages": [
                        {"role": "system", "content": sys_msg},
                        {"role": "user", "content": user_msg + "\n\n" + retry_hint},
                    ],
                    "temperature": 0.1,
                    "stream": False,
                }).encode("utf-8")
                r_req = urllib.request.Request(
                    f"{base_url}/chat/completions",
                    data=r_payload,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                    method="POST",
                )
                with opener.open(r_req, timeout=90) as r_resp:
                    r_data = json.loads(r_resp.read().decode("utf-8", errors="replace"))
                r_choices = r_data.get("choices") or []
                r_raw = str((r_choices[0].get("message") or {}).get("content", "")) if r_choices else ""
                r_ext = extract_files(r_raw, clean_targets)
                for p in missing:
                    if p in r_ext:
                        generated[p] = r_ext[p]
                missing = [p for p in clean_targets if p not in generated]
            except Exception:
                pass
        if missing:
            return {"status": "missing_files", "model": model, "transport": transport, "error": f"Missing target file blocks: {', '.join(missing)}"}

    with _get_workspace_lock(workspace):
        ok, verify_out = _run_verify(workspace, generated, str(task.get("verify_cmd") or ""))
        if ok:
            for rel, content in generated.items():
                _atomic_write_text(workspace / rel, content)
        elif transport == "opencode-cli":
            # Roll back any broken direct-disk tool edits to pre-run state (never follow symlinks)
            for rel, orig_b in pre_bytes.items():
                fp = workspace / rel
                if fp.is_symlink():
                    fp.unlink(missing_ok=True)
                    continue
                if not fp.resolve().is_relative_to(ws_resolved):
                    continue
                if orig_b is None:
                    fp.unlink(missing_ok=True)
                else:
                    _atomic_write_text(fp, orig_b.decode("utf-8", errors="replace"))
    return {
        "status": "passed" if ok else "verify_failed",
        "model": model,
        "transport": transport,
        "verified_in_dispatch": True,
        "error": "" if ok else verify_out[:300],
    }


def _tail_err(text: str, limit: int = 400) -> str:
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    return "..." + s[-(limit - 3):]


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
    eligible_by_id = {
        str(n.get("id") or ""): n
        for n in nodes
        if n.get("online") and n.get("enabled_by_user")
        and not (n.get("agent_online") and not n.get("orchestrator_control_enabled", True))
    }
    eligible = list(eligible_by_id.values())

    max_retries = int(args.get("max_retries", 2))
    cloud_masters = {"deepseek", "nemotron", "openai"}
    agy_aliases = {"antigravity", "agy-cli", "agy"}
    ag_bridge = AntigravityBridge()

    results: list[dict[str, Any]] = []
    results_lock = threading.Lock()
    ep_active_tasks: dict[str, set[str]] = {}
    t_batch0 = time.monotonic()

    wave_info = compute_task_waves(plan.get("tasks", []))
    wave_of: dict[str, int] = wave_info["waves"]
    passed_ids = {str(t.get("id") or "") for t in plan.get("tasks", []) if str(t.get("status") or "").lower() == "passed"}
    failed_ids: set[str] = set()
    remaining_pending: dict[str, dict[str, Any]] = {str(t.get("id") or "task"): t for t in pending}
    waves_executed = 0

    def _run_one_task(ep_id: str, task: dict[str, Any], wave_num: int) -> None:
        from mcp_server.verify_report import (
            format_scrap_memory_for_prompt,
            load_scrap_report,
            load_workspace_lessons,
        )

        tid = str(task.get("id") or "task")
        started_at = round(time.time(), 3)
        t0 = time.monotonic()
        st = "failed"
        mdl = ep_id
        err = ""
        attempts = 1
        transport = ""

        # Inject auto-extracted input schemas/API/datasheet refs + remembered scrap post-mortem memory
        base_instr = str(task.get("instruction") or "")
        base_ep = str(ep_id or "").split(":", 1)[0].strip().lower()
        active_ep_key = (
            "antigravity" if base_ep in ("agy-cli", "antigravity", "agy")
            else "nemotron" if base_ep in ("nvidia", "nemotron")
            else "openai" if base_ep in ("openai", "codex")
            else "deepseek" if base_ep in ("deepseek", "deepseek-dgx")
            else base_ep
        )
        from mcp_server.spec_context import build_task_spec_context
        instr_chunks = [base_instr]
        spec_ctx = build_task_spec_context(
            Path(ws),
            task,
            include_image_paths=active_ep_key in ("antigravity", "openai", "nemotron"),
        )
        if spec_ctx:
            instr_chunks.append(spec_ctx)
        scrap_mem = format_scrap_memory_for_prompt(
            load_scrap_report(ws, tid),
            load_workspace_lessons(ws, exclude_task_id=tid, role=str(task.get("role") or "")),
        )
        if scrap_mem:
            instr_chunks.append(scrap_mem)
        effective_instr = "\n\n".join(instr_chunks)
        task_with_mem = dict(task)
        task_with_mem["instruction"] = effective_instr

        # Pre-flight context truncation warning for direct-HTTP endpoints
        ctx_warn = ""
        if active_ep_key not in ("antigravity", "openai", "nemotron"):
            from mcp_server.executor import assess_context_truncation
            cchk = assess_context_truncation(Path(ws), list(task.get("target_files") or []), list(task.get("context_files") or []))
            if cchk.get("truncated"):
                bad_f = list(cchk.get("truncated_files") or []) + list(cchk.get("dropped_files") or [])
                ctx_warn = f"Context truncated/dropped ({', '.join(bad_f[:3])}) — consider agentic endpoint or trimming context_files"

        try:
            store.update_task(tid, status="running", last_worker=ep_id, context_warning=ctx_warn)
        except Exception:
            pass
        with results_lock:
            s = ep_active_tasks.setdefault(active_ep_key, set())
            s.add(tid)
            active_label = ",".join(sorted(s))
        try:
            client.store.update(active_tasks={active_ep_key: active_label})
        except Exception:
            pass
        try:
            if ep_id == "agy-cli":
                transport = "agy-cli"
                res = ag_bridge.escalate_task(
                    instruction=effective_instr,
                    workspace_dir=ws,
                    target_files=list(task.get("target_files") or []),
                    context_files=list(task.get("context_files") or []),
                    verify_cmd=str(task.get("verify_cmd") or ""),
                    task_id=tid,
                    auto_apply=True,
                )
                st = str(res.get("status") or "failed")
                mdl = str(res.get("model") or "agy-cli")
                err = _tail_err(res.get("error", ""), 500) if st != "passed" else ""
                worker_label = f"agy-cli:{mdl}" if mdl and mdl != "agy-cli" else "agy-cli"

            elif ep_id in cloud_masters:
                peer_res = _dispatch_openai_peer(task_with_mem, ep_id, ws, store=client.store)
                st = str(peer_res.get("status") or "error")
                mdl = str(peer_res.get("model") or ep_id)
                transport = str(peer_res.get("transport") or "http")
                err = _tail_err(peer_res.get("error") or "", 500) if st != "passed" else ""
                worker_label = f"{ep_id}:{mdl}".strip(":")

            else:
                transport = "ollama"
                assigned = str(task.get("assigned_node") or "auto")
                pref_model = str(task.get("preferred_model") or "") if assigned in (ep_id, "auto", "") else ""
                if not pref_model:
                    try:
                        sel_models = (client.store.read().get("selected_models") or {})
                        pref_model = str(sel_models.get(ep_id) or "").strip()
                    except Exception:
                        pref_model = ""
                try:
                    res = executor.execute_task(
                        instruction=effective_instr,
                        workspace_dir=ws,
                        target_files=list(task.get("target_files") or []),
                        context_files=list(task.get("context_files") or []),
                        verify_cmd=str(task.get("verify_cmd") or ""),
                        preferred_node=ep_id,
                        preferred_model=pref_model,
                        max_retries=max_retries,
                        auto_apply=True,
                        task_id=tid,
                        strict_node=True,
                        strict_model=bool(pref_model),
                    )
                except Exception as exc:
                    res = {"status": "failed", "node": ep_id, "model": pref_model, "last_error": str(exc)}
                st = str(res.get("status") or "failed")
                mdl = str(res.get("model") or "")
                attempts = len(res.get("attempts") or []) or 1
                err = _tail_err(res.get("last_error", res.get("reason", "")), 500) if st != "passed" else ""
                worker_label = f"{ep_id}:{mdl}".strip(":")
        finally:
            with results_lock:
                s = ep_active_tasks.get(active_ep_key)
                if s is not None:
                    s.discard(tid)
                    if not s:
                        ep_active_tasks.pop(active_ep_key, None)
                        rem_label = ""
                    else:
                        rem_label = ",".join(sorted(s))
                else:
                    rem_label = ""
            try:
                client.store.update(active_tasks={active_ep_key: rem_label})
            except Exception:
                pass

        finished_at = round(time.time(), 3)
        elapsed = round(time.monotonic() - t0, 2)
        try:
            store.update_task(tid, status=st, last_worker=worker_label, last_error=err, attempts=attempts)
        except Exception:
            pass
        record_outcome(
            phase="execute",
            task_id=tid,
            role=str(task.get("role") or "coding"),
            skills_needed=list(task.get("skills_needed") or []),
            endpoint=ep_id,
            model=mdl,
            status=st,
            elapsed_s=elapsed,
            attempts=attempts,
            error=_tail_err(err, 400) if st != "passed" else "",
        )
        with results_lock:
            if st == "passed":
                passed_ids.add(tid)
            else:
                failed_ids.add(tid)
            results.append({
                "task_id": tid,
                "wave": wave_num,
                "depends_on": list(task.get("depends_on") or []),
                "node": ep_id,
                "assigned_endpoint": ep_id,
                "model": mdl,
                "transport": transport,
                "status": st,
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_s": elapsed,
                "target_files": list(task.get("target_files") or []),
                "attempts": attempts,
                "error": _tail_err(err, 500) if st != "passed" else "",
            })

    # DAG Wave Scheduler:
    # Run every ready task in parallel (1 thread per distinct endpoint, serial within an endpoint).
    # As soon as a wave finishes and its tasks pass verification, newly unblocked dependents
    # automatically launch in the next wave on their exact assigned endpoints!
    while remaining_pending:
        ready_now: list[dict[str, Any]] = []
        for tid, task in list(remaining_pending.items()):
            deps = [str(d).strip() for d in (task.get("depends_on") or []) if str(d).strip()]
            if tid in wave_info["cycles"]:
                results.append({
                    "task_id": tid,
                    "wave": wave_of.get(tid, 0),
                    "depends_on": deps,
                    "node": "",
                    "assigned_endpoint": (task.get("assigned_endpoints") or [""])[0],
                    "model": "",
                    "status": "blocked_by_dependency",
                    "started_at": 0.0,
                    "finished_at": 0.0,
                    "elapsed_s": 0.0,
                    "target_files": list(task.get("target_files") or []),
                    "attempts": 0,
                    "error": f"Circular depends_on detected: {', '.join(deps)}",
                })
                remaining_pending.pop(tid, None)
                continue
            if all(d in passed_ids for d in deps):
                ready_now.append(task)
                remaining_pending.pop(tid, None)

        if not ready_now:
            # Everything left is blocked by a failed or unscheduled prerequisite
            for tid, task in remaining_pending.items():
                deps = [str(d).strip() for d in (task.get("depends_on") or []) if str(d).strip()]
                unmet = [d for d in deps if d not in passed_ids]
                results.append({
                    "task_id": tid,
                    "wave": wave_of.get(tid, 0),
                    "depends_on": deps,
                    "node": "",
                    "assigned_endpoint": (task.get("assigned_endpoints") or [""])[0],
                    "model": "",
                    "status": "blocked_by_dependency",
                    "started_at": 0.0,
                    "finished_at": 0.0,
                    "elapsed_s": 0.0,
                    "target_files": list(task.get("target_files") or []),
                    "attempts": 0,
                    "error": f"Unmet depends_on: {', '.join(unmet)}",
                })
            break

        ready_now.sort(key=lambda t: (int(t.get("priority") or 999), str(t.get("id") or "")))
        waves_executed += 1
        endpoint_queues: dict[str, list[dict[str, Any]]] = {}
        unassigned_queue: list[dict[str, Any]] = []

        for task in ready_now:
            tid = str(task.get("id") or "task")
            eps = [str(e).strip() for e in (task.get("assigned_endpoints") or []) if str(e).strip()]
            if not eps:
                unassigned_queue.append(task)
                continue
            ep = eps[0]
            ep_low = ep.lower()
            if ep_low in agy_aliases:
                endpoint_queues.setdefault("agy-cli", []).append(task)
            elif ep_low in cloud_masters or ep_low in ("nvidia", "codex", "deepseek-dgx"):
                canon_cloud = (
                    "nemotron" if ep_low == "nvidia"
                    else "openai" if ep_low == "codex"
                    else "deepseek" if ep_low == "deepseek-dgx"
                    else ep_low
                )
                endpoint_queues.setdefault(canon_cloud, []).append(task)
            else:
                if ep not in eligible_by_id:
                    err_msg = f"Assigned endpoint '{ep}' is offline, disabled, or locked (strict pin — not rerouted)."
                    try:
                        store.update_task(tid, status="failed", last_worker=ep, last_error=err_msg, attempts=0)
                    except Exception:
                        pass
                    with results_lock:
                        failed_ids.add(tid)
                        results.append({
                            "task_id": tid,
                            "wave": wave_of.get(tid, waves_executed),
                            "depends_on": list(task.get("depends_on") or []),
                            "node": ep,
                            "assigned_endpoint": ep,
                            "model": "",
                            "status": "failed",
                            "started_at": round(time.time(), 3),
                            "finished_at": round(time.time(), 3),
                            "elapsed_s": 0.0,
                            "target_files": list(task.get("target_files") or []),
                            "attempts": 0,
                            "error": err_msg,
                        })
                    continue
                endpoint_queues.setdefault(ep, []).append(task)

        unassigned_lock = threading.Lock()
        unassigned_items = list(unassigned_queue)

        def _pop_unassigned() -> dict[str, Any] | None:
            with unassigned_lock:
                return unassigned_items.pop(0) if unassigned_items else None

        if unassigned_items and not eligible:
            for task in unassigned_items:
                tid = str(task.get("id") or "task")
                failed_ids.add(tid)
                results.append({
                    "task_id": tid,
                    "wave": wave_of.get(tid, waves_executed),
                    "depends_on": list(task.get("depends_on") or []),
                    "node": "",
                    "assigned_endpoint": "",
                    "model": "",
                    "status": "escalate_to_master",
                    "started_at": 0.0,
                    "finished_at": 0.0,
                    "elapsed_s": 0.0,
                    "target_files": list(task.get("target_files") or []),
                    "attempts": 0,
                    "error": "No online, enabled, unlocked worker nodes available.",
                })
            unassigned_items = []

        def _endpoint_worker(ep_id: str, pinned_tasks: list[dict[str, Any]], can_steal: bool, w_num: int = waves_executed) -> None:
            for t in pinned_tasks:
                _run_one_task(ep_id, t, wave_of.get(str(t.get("id") or ""), w_num))
            if can_steal:
                while True:
                    t = _pop_unassigned()
                    if t is None:
                        return
                    _run_one_task(ep_id, t, wave_of.get(str(t.get("id") or ""), w_num))

        threads: list[threading.Thread] = []
        started_eps: set[str] = set()
        for ep_id, pinned_tasks in endpoint_queues.items():
            started_eps.add(ep_id)
            can_steal = ep_id in eligible_by_id
            threads.append(threading.Thread(target=_endpoint_worker, args=(ep_id, pinned_tasks, can_steal, waves_executed), daemon=True))
        if unassigned_items:
            for nid in eligible_by_id:
                if nid not in started_eps:
                    threads.append(threading.Thread(target=_endpoint_worker, args=(nid, [], True, waves_executed), daemon=True))

        for th in threads:
            th.start()
        for th in threads:
            th.join()

    passed = sum(1 for r in results if r["status"] == "passed")
    passed_by_worker = sum(1 for r in results if r["status"] == "passed" and r.get("node") != "agy-cli")
    escalated = sum(1 for r in results if r["status"] == "escalate_to_master")
    failed = len(results) - passed - escalated

    remaining_ids = [str(t.get("id") or "") for t in store.pending_tasks()]
    final_gate: dict[str, Any] | None = None
    gate_failed = False
    if not remaining_ids and failed == 0:
        from mcp_server.pipeline_runner import run_pcb_final_acceptance_gate
        final_gate = run_pcb_final_acceptance_gate(ws)
        if final_gate.get("applicable"):
            try:
                from orchestrator.state import atomic_write_json as _awj, file_lock as _fl
                with _fl(store.plan_path):
                    cur_p = store.load_plan()
                    cur_p["final_acceptance_gate"] = final_gate
                    cur_p["updated_at"] = time.time()
                    if not final_gate.get("ok"):
                        cur_p["status"] = "erc_failed"
                        gate_failed = True
                    _awj(store.plan_path, cur_p)
                    store._sync_status_md(cur_p)
            except Exception:
                gate_failed = not bool(final_gate.get("ok"))
    try:
        store.save_assignments({}, selected_task_ids=[])
    except Exception:
        pass
    if not _is_fast_mode(client):
        client.store.update(next_mode_hint="assign-chooser")
    return {
        "ok": failed == 0 and not gate_failed,
        "total": len(results),
        "passed": passed,
        "passed_by_worker": passed_by_worker,
        "escalated": escalated,
        "failed": failed,
        "final_acceptance_gate": final_gate,
        "waves_executed": waves_executed,
        "max_wave": wave_info["max_wave"],
        "remaining_pending_ids": remaining_ids,
        "endpoints_used": sorted(set(r.get("node") for r in results if r.get("node"))),
        "nodes_used": [n.get("id") for n in eligible],
        "elapsed_s": round(time.monotonic() - t_batch0, 2),
        "results": sorted(results, key=lambda r: (r.get("wave", 0), r["task_id"])),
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
        try:
            plan = store.save_plan(
                title=str(args["title"]),
                summary=str(args.get("summary", "")),
                tasks=list(args.get("tasks", [])),
                checklist=list(args.get("checklist", [])),
                master=master_id,
                phases=args.get("phases"),
                complexity_score=args.get("complexity_score"),
                complexity_tier=str(args.get("complexity_tier") or ""),
                mode=str(args.get("mode") or "guard"),
            )
        except PlanOverwriteGuardError as exc:
            return {
                "ok": False,
                "guarded": True,
                "plan_path": str(store.plan_path),
                "error": str(exc),
                "counts": exc.counts,
            }
        is_fast = _is_fast_mode(client)
        client.store.update(
            active_mode="auto-plan" if is_fast else "plan",
            active_plan_path=str(store.plan_path),
            next_mode_hint="" if is_fast else "assign-chooser",
        )
        from mcp_server.pcb_template import audit_pcb_plan
        from mcp_server.plan_analyzer import audit_plan_against_capabilities
        pcb_advisories = audit_pcb_plan(plan.get("tasks", []))
        cap_audit = audit_plan_against_capabilities(ws, plan, client=client)
        return {
            "ok": True,
            "plan_path": str(store.plan_path),
            "complexity_score": plan.get("complexity_score"),
            "complexity_tier": plan.get("complexity_tier"),
            "phase_count": len(plan.get("phases") or []),
            "pcb_advisories": pcb_advisories,
            "feasibility_score": cap_audit.get("feasibility_score"),
            "capability_findings": cap_audit.get("findings"),
            "manual_requirements": cap_audit.get("manual_requirements"),
            "plan": plan,
        }

    if name == "fleet_update_plan":
        ws = _default_ws(args)
        store = PlanStore(ws)
        master_id = client.get_active_master().get("id", "deepseek")
        plan = store.update_plan_delta(
            operations=list(args.get("operations") or []),
            summary=str(args.get("summary") or ""),
            author=master_id,
        )
        client.store.update(active_plan_path=str(store.plan_path))
        return {
            "ok": True,
            "plan_path": str(store.plan_path),
            "revision": plan.get("revision"),
            "counts": compute_plan_counts(plan),
            "latest_change": (plan.get("change_log") or [])[-1] if plan.get("change_log") else {},
            "plan": plan,
        }

    if name == "fleet_plan_revisions":
        ws = _default_ws(args)
        store = PlanStore(ws)
        action = str(args.get("action") or "list").strip().lower()
        if action == "restore":
            rev = int(args.get("rev") or 0)
            if rev < 1:
                raise ValueError("action='restore' requires positive integer `rev`")
            plan = store.restore_revision(rev)
            return {
                "ok": True,
                "plan_path": str(store.plan_path),
                "restored_from_rev": rev,
                "revision": plan.get("revision"),
                "counts": compute_plan_counts(plan),
            }
        return {
            "ok": True,
            "plan_path": str(store.plan_path),
            "revisions": store.list_revisions(),
        }

    if name == "fleet_analyze_plan":
        from mcp_server.plan_analyzer import analyze_and_refine_plan
        ws = _default_ws(args)
        st_cfg = client.store.read()
        return analyze_and_refine_plan(
            ws,
            client=client,
            endpoint_id=str(args.get("endpoint_id") or st_cfg.get("replan_endpoint") or "auto"),
            model_override=str(st_cfg.get("replan_model") or ""),
            use_llm=bool(args.get("use_llm", True)),
            auto_apply_refinements=bool(args.get("auto_apply_refinements", False)),
        )

    if name == "fleet_get_plan":
        store = PlanStore(_default_ws(args))
        return {"plan_path": str(store.plan_path), "plan": store.load_plan()}

    if name == "fleet_execute_batch":
        return _execute_batch(args, client, executor)

    if name == "fleet_execute_task":
        from mcp_server.verify_report import (
            format_scrap_memory_for_prompt,
            load_scrap_report,
            load_workspace_lessons,
        )

        ws = _default_ws(args)
        client.store.set_mode("auto-execute" if _is_fast_mode(client) else "execute")
        single_tid = str(args.get("task_id") or "").strip()
        single_instr = str(args["instruction"])
        if single_tid:
            single_role = ""
            try:
                ptask = next((t for t in PlanStore(ws).load_plan().get("tasks", []) if str(t.get("id") or "") == single_tid), None)
                single_role = str((ptask or {}).get("role") or "")
            except Exception:
                pass
            mem = format_scrap_memory_for_prompt(
                load_scrap_report(ws, single_tid),
                load_workspace_lessons(ws, exclude_task_id=single_tid, role=single_role),
            )
            if mem:
                single_instr = f"{single_instr}\n\n{mem}"
        res = executor.execute_task(
            instruction=single_instr,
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
        results_lock = threading.Lock()

        task_status_by_id = {
            str(t.get("id") or ""): str(t.get("status") or "pending").lower()
            for t in plan.get("tasks", [])
        }

        def _run_check(item: dict[str, Any]) -> dict[str, Any]:
            cmd = str(item.get("verify_cmd") or "").strip()
            eps = [str(e).strip() for e in (item.get("assigned_endpoints") or []) if str(e).strip()]
            ep_label = ",".join(eps) if eps else "local"
            linked_tid = str(item.get("task_id") or "").strip()
            if linked_tid and task_status_by_id.get(linked_tid) in ("pending", "running", "mcp_required", "aborted"):
                return {
                    "id": item["id"],
                    "description": item["description"],
                    "status": "waiting",
                    "endpoint": ep_label,
                    "started_at": round(time.time(), 3),
                    "finished_at": round(time.time(), 3),
                    "elapsed_s": 0.0,
                    "evidence": f"Skipped — linked task {linked_tid} is {task_status_by_id.get(linked_tid)}.",
                }
            started_at = round(time.time(), 3)
            t0 = time.monotonic()
            if not cmd:
                if ep_label.lower() in ("agy-cli", "antigravity", "agy") and ag_bridge_ready:
                    review_res = ag_bridge.review_check(
                        description=str(item["description"]),
                        workspace_dir=ws,
                        check_id=str(item["id"]),
                        timeout_s=60.0,
                    )
                    ev = str(review_res.get("evidence") or "reviewed via agy-cli")[:600]
                    st = str(review_res.get("status") or "manual_review")
                    elapsed = round(time.monotonic() - t0, 2)
                    store.update_checklist_item(item["id"], st, ev)
                    record_outcome(
                        phase="analyze",
                        task_id=str(item.get("task_id") or item["id"]),
                        role="analyzer",
                        endpoint=ep_label,
                        model=ep_label,
                        status=st,
                        elapsed_s=elapsed,
                        attempts=1,
                        error=ev[:300] if st != "passed" else "",
                    )
                    return {"id": item["id"], "description": item["description"], "status": st, "verification_type": "agy-cli", "endpoint": ep_label, "started_at": started_at, "finished_at": round(time.time(), 3), "elapsed_s": elapsed, "evidence": ev}
                return {"id": item["id"], "description": item["description"], "status": "manual_review", "verification_type": "manual_review", "endpoint": ep_label, "started_at": started_at, "finished_at": round(time.time(), 3), "elapsed_s": 0.0, "evidence": "No shell verify_cmd provided (manual review required)."}
            try:
                from mcp_server.executor import safe_verify_env
                proc = subprocess.run(cmd, shell=True, cwd=ws, env=safe_verify_env(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
                st = "passed" if proc.returncode == 0 else "failed"
            except Exception as exc:
                st = "failed"
                out = str(exc)
            elapsed = round(time.monotonic() - t0, 2)
            store.update_checklist_item(item["id"], st, out)
            record_outcome(
                phase="analyze",
                task_id=str(item.get("task_id") or item["id"]),
                role="analyzer",
                endpoint=ep_label,
                model=ep_label,
                status=st,
                elapsed_s=elapsed,
                attempts=1,
                error=out[:300] if st != "passed" else "",
            )
            return {"id": item["id"], "description": item["description"], "status": st, "endpoint": ep_label, "started_at": started_at, "finished_at": round(time.time(), 3), "elapsed_s": elapsed, "evidence": out}

        if items:
            with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
                for r in pool.map(_run_check, items):
                    with results_lock:
                        results.append(r)

        # Auto-promote linked tasks to `passed` when ALL checklist items linked to them are verified.
        # Keeps CurrentStatusWindow and .fleet/STATUS.md consistent even if a task was built outside
        # fleet_execute_batch or already existed before verification.
        refreshed_plan = store.load_plan()
        checks_by_task: dict[str, list[dict[str, Any]]] = {}
        for c in refreshed_plan.get("checklist", []):
            tid = str(c.get("task_id") or "").strip()
            if tid:
                checks_by_task.setdefault(tid, []).append(c)
        for t in refreshed_plan.get("tasks", []):
            tid = str(t.get("id") or "").strip()
            linked = checks_by_task.get(tid) or []
            if not linked:
                continue
            cur_st = str(t.get("status") or "pending").lower()
            targets_ok = all(
                not (Path(ws) / rel).is_symlink()
                and (Path(ws) / rel).resolve().is_relative_to(Path(ws).resolve())
                and (Path(ws) / rel).is_file()
                and (Path(ws) / rel).stat().st_size > 0
                for rel in (t.get("target_files") or [])
                if str(rel).strip()
            )
            if (
                cur_st not in ("passed", "aborted", "mcp_required")
                and targets_ok
                and all(str(c.get("status") or "").lower() == "passed" for c in linked)
            ):
                existing_worker = str(t.get("last_worker") or "").strip()
                if not existing_worker:
                    eps = [str(e).strip() for e in (t.get("assigned_endpoints") or []) if str(e).strip()]
                    existing_worker = eps[0] if eps else "verified"
                try:
                    store.update_task(
                        tid,
                        status="passed",
                        last_worker=existing_worker,
                        last_error="",
                        attempts=max(1, int(t.get("attempts") or 0)),
                    )
                except Exception:
                    pass

        # Refresh phase gate statuses atomically via PlanStore (holds _PLAN_LOCK + flock)
        try:
            store.refresh_phase_gates()
        except Exception:
            pass

        all_ok = bool(results) and all(r["status"] == "passed" for r in results)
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

    if name == "fleet_raise_issue":
        from mcp_server.issues import FATAL_TYPES, NEEDS_INPUT_TYPES, IssueStore
        ws = _default_ws(args)
        istore = IssueStore(ws)
        rec = istore.raise_issue(
            task_id=str(args.get("task_id") or ""),
            issue_type=str(args.get("type") or "MISSING_INPUT"),
            title=str(args.get("title") or ""),
            needed=str(args.get("needed") or ""),
            severity=str(args.get("severity") or "blocker"),
            source=str(args.get("source") or "analyzer"),
            default_suggestion=str(args.get("default_suggestion") or ""),
            evidence=str(args.get("evidence") or ""),
        )
        pstore = PlanStore(ws)
        tid = str(rec.get("task_id") or "")
        if tid and pstore.load_plan():
            open_cnt = len(istore.open_issues_for_task(tid))
            new_st = "blocked_fatal" if rec["type"] in FATAL_TYPES else ("needs_input" if rec["type"] in NEEDS_INPUT_TYPES else "")
            upd: dict[str, Any] = {"open_issue_count": open_cnt, "error_type": rec["type"]}
            if new_st and rec["severity"] == "blocker":
                upd.update(status=new_st, paused_branch=True, stage=f"Waiting on issue ({rec['type']})", last_error=f"[{rec['type']}] {rec['title']}")
            pstore.update_task(tid, **upd)
            pstore.refresh_phase_gates()
        return {"ok": True, "issue": rec, "issues_md": str(istore.issues_md_path)}

    if name == "fleet_resolve_issue":
        from mcp_server.issues import IssueStore
        ws = _default_ws(args)
        istore = IssueStore(ws)
        rec = istore.resolve_issue(
            issue_id=str(args.get("issue_id") or ""),
            resolution=str(args.get("resolution") or ""),
            resolved_by="user",
            attached_files=list(args.get("attached_files") or []),
            accept_default=bool(args.get("accept_default", False)),
        )
        tid = str(rec.get("task_id") or "")
        pstore = PlanStore(ws)
        if tid and pstore.load_plan():
            open_rem = istore.open_issues_for_task(tid)
            upd = {"open_issue_count": len(open_rem)}
            if bool(args.get("resume_task", True)) and not open_rem:
                upd.update(
                    status="pending",
                    paused_branch=False,
                    error_type="",
                    stage="Issue resolved — ready to resume",
                    last_error="",
                    diagnosis_alert="",
                )
            pstore.update_task(tid, **upd)
            pstore.refresh_phase_gates()
        return {"ok": True, "issue": rec}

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
