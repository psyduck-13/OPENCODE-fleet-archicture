"""Failed-Task Replanner — analyzes a max-retried-failed task using a user-selected
endpoint (cloud, Antigravity, or local ZeroTier node) and generates an optimized
replacement task or smaller interdependent subtask breakdown.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.request

from mcp_server.antigravity_bridge import AntigravityBridge
from mcp_server.pipeline_runner import _canonical_ep_key
from mcp_server.planner import PlanStore
from mcp_server.verify_report import (
    format_scrap_memory_for_prompt,
    load_abort_report,
    load_scrap_report,
    load_verify_report,
)
from orchestrator.fleet_client import FleetClient
from orchestrator.state import load_masters_config

_CLOUD_EPS = {"deepseek", "nemotron", "openai"}
_AGY_EPS = {"agy-cli", "antigravity", "agy"}


def _build_endpoint_capabilities_summary(client: FleetClient) -> str:
    """Summarize enabled online & local endpoints with their execution capabilities for the replanner."""
    st = client.store.read()
    en_online = st.get("enabled_online_endpoints") or {}
    lines: list[str] = ["AVAILABLE ENDPOINTS & CAPABILITIES (choose the best fit per subtask):"]
    agentic_specs = [
        ("openai", "OpenAI GPT (Agentic CLI — can read unlimited workspace files, run tools, multi-file writes)"),
        ("agy-cli", "Antigravity (Agentic CLI — can read unlimited workspace files, run tools, multi-file writes)"),
        ("nemotron", "NVIDIA NIM (Agentic CLI — 180s timeout; best for short/medium tasks, avoid 4+ file megatasks)"),
    ]
    for eid, desc in agentic_specs:
        st_key = "antigravity" if eid == "agy-cli" else eid
        if en_online.get(st_key, True):
            lines.append(f"  - `{eid}`: {desc}")
    if en_online.get("deepseek", True):
        from mcp_server.executor import MAX_TOTAL_CONTEXT_CHARS
        cap_kb = max(1, MAX_TOTAL_CONTEXT_CHARS // 1000)
        lines.append(f"  - `deepseek`: DeepSeek DGX (Direct HTTP — very fast single-turn ===FILE: output; best for <=2 target_files & <={cap_kb}KB context_files; NO file-read tools)")
    try:
        for n in client.get_all_nodes(timeout=1.5):
            if n.get("online") and n.get("enabled_by_user") and n.get("ollama_status") == "active":
                nid = str(n.get("id") or "")
                nname = str(n.get("name") or nid)
                loaded = list(n.get("loaded_models") or [])
                mdl = loaded[0] if loaded else ((n.get("installed_models") or [""])[0])
                lines.append(f"  - `{nid}` ({nname}, model `{mdl}`): Local ZeroTier Ollama (Direct HTTP — fast for <=1-2 target_files & compact context; NO file-read tools)")
    except Exception:
        pass
    return "\n".join(lines)


def build_replan_prompt(
    plan: dict[str, Any],
    task: dict[str, Any],
    scrap_report: dict[str, Any],
    verify_report: dict[str, Any] | None = None,
    abort_report: dict[str, Any] | None = None,
    user_guidance: str = "",
    diagnosis_report: dict[str, Any] | None = None,
    context_truncation: dict[str, Any] | None = None,
    available_endpoints_summary: str = "",
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for the user-selected replanning endpoint."""
    tid = str(task.get("id") or "task")
    sys_msg = (
        "You are a senior systems & software architect replanning a failed pipeline task.\n"
        "Analyze the project problem statement, the failed task specification, its AI root-cause diagnosis, "
        "context truncation status, and its max-retried-failed post-mortem report.\n"
        "Decide whether to:\n"
        "  (A) Rewrite the task with a much clearer, narrower, failure-proof instruction and verify_cmd, OR\n"
        "  (B) Break the task down into 2-4 smaller, sequential or parallel interdependent subtasks "
        f"(`{tid}a`, `{tid}b`, `{tid}c`, ...) so each piece is simpler and reliably verifiable.\n\n"
        "STRICT SCOPE & ENDPOINT-ROUTING GUARDRAILS (mandatory to prevent repeat failures):\n"
        "  - Each output task MUST have AT MOST 2 `target_files` and AT MOST 4 compact `context_files`.\n"
        "  - Keep each `instruction` concise (<= 250 words) and concrete — NEVER pack 3+ files, unit tests, "
        "and validators into a single giant task; split them into sequential subtasks instead.\n"
        "  - If the prior task failed with timeouts or `Missing target file blocks` / `REASONING_BUDGET_EXHAUSTED`, "
        "you MUST choose `strategy: \"split_subtasks\"` and produce 2-3 smaller focused subtasks.\n"
        "  - You MUST choose the best `assigned_endpoint` for each subtask from AVAILABLE ENDPOINTS:\n"
        "      * NEVER re-assign to the same failing endpoint if the root cause was `ENDPOINT_LIMIT` (timeouts/quota/variant) "
        "or `MISSING_CONTEXT` (context truncated on a direct-HTTP endpoint).\n"
        "      * Route multi-file or large-context subtasks to an Agentic CLI endpoint (`openai` or `agy-cli`).\n"
        "      * Route lean 1-2 file, compact-context subtasks to fast Direct HTTP / local endpoints (`deepseek` or local ZeroTier nodes).\n\n"
        "Return ONLY valid JSON (no commentary outside JSON) with this exact schema:\n"
        "{\n"
        '  "analysis": "Root cause of why the previous task kept failing and how this replan + endpoint routing fixes it",\n'
        '  "strategy": "optimize_single" | "split_subtasks",\n'
        '  "tasks": [\n'
        "    {\n"
        f'      "id": "{tid}a",\n'
        '      "title": "Short clear subtask title",\n'
        '      "role": "coding|pcb|cad|graphics|math|research|analyzer",\n'
        '      "assigned_endpoint": "openai|agy-cli|deepseek|<local_node_id>",\n'
        '      "endpoint_reason": "Short reason why this endpoint fits this subtask",\n'
        '      "instruction": "Exact, concrete, unambiguous engineering instructions avoiding all prior mistakes",\n'
        '      "target_files": ["relative/file/path"],\n'
        '      "context_files": ["relative/context/path"],\n'
        '      "verify_cmd": "Concrete shell command exiting 0 on success",\n'
        '      "complexity": "low|medium|high",\n'
        '      "depends_on": []\n'
        "    }\n"
        "  ],\n"
        '  "checklist": [\n'
        "    {\n"
        f'      "id": "chk_{tid}a",\n'
        '      "description": "What this verification gate asserts",\n'
        '      "verify_cmd": "Concrete shell command exiting 0 on success",\n'
        f'      "task_id": "{tid}a"\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    parts = [
        f"PROJECT PROBLEM STATEMENT:\nTitle: {plan.get('title', '')}\nSummary: {plan.get('summary', '')}",
        "FAILED TASK SPECIFICATION:\n" + json.dumps({
            "id": tid,
            "title": task.get("title", ""),
            "role": task.get("role", "coding"),
            "previous_assigned_endpoints": task.get("assigned_endpoints") or [],
            "instruction": task.get("instruction", ""),
            "target_files": task.get("target_files") or [],
            "context_files": task.get("context_files") or [],
            "verify_cmd": task.get("verify_cmd", ""),
            "complexity": task.get("complexity", "medium"),
            "depends_on": task.get("depends_on") or [],
            "attempts": task.get("attempts", 0),
            "retry_budget": task.get("retry_budget", 10),
            "last_error": task.get("last_error", ""),
        }, indent=2),
    ]
    if available_endpoints_summary:
        parts.append(available_endpoints_summary)
    if diagnosis_report:
        parts.append("AI ROOT-CAUSE DIAGNOSIS OF REPEATED FAILURES:\n" + json.dumps({
            "category": diagnosis_report.get("category"),
            "recommended_action": diagnosis_report.get("recommended_action"),
            "summary_bullets": diagnosis_report.get("summary_bullets"),
            "suggested_fix": diagnosis_report.get("suggested_fix"),
            "context_truncated": diagnosis_report.get("context_truncated"),
            "truncated_files": diagnosis_report.get("truncated_files"),
        }, indent=2))
    if context_truncation and context_truncation.get("truncated"):
        from mcp_server.executor import MAX_TOTAL_CONTEXT_CHARS
        cap_kb = max(1, MAX_TOTAL_CONTEXT_CHARS // 1000)
        parts.append(f"PRE-FLIGHT CONTEXT TRUNCATION CHECK (direct-HTTP {cap_kb}KB cap exceeded):\n" + json.dumps(context_truncation, indent=2))
    if scrap_report:
        parts.append("MAX-RETRIED-FAILED POST-MORTEM REPORT:\n" + format_scrap_memory_for_prompt(scrap_report))
    if verify_report and verify_report.get("bugs"):
        parts.append("LATEST VERIFICATION BUGS:\n" + json.dumps(verify_report.get("bugs")[:10], indent=2))
    if abort_report and abort_report.get("handoff_summary"):
        parts.append("ABORT HANDOFF SUMMARY:\n" + str(abort_report.get("handoff_summary")))
    from mcp_server.pcb_template import domain_replan_guidance
    dom_guidance = domain_replan_guidance(task)
    if dom_guidance:
        parts.append(dom_guidance)
    if user_guidance.strip():
        parts.append("ADDITIONAL USER GUIDANCE:\n" + user_guidance.strip())
    return sys_msg, "\n\n".join(parts)


def extract_replan_json(raw_text: str) -> dict[str, Any]:
    """Robustly extract the JSON replan payload from raw LLM output."""
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("Endpoint returned empty output")
    # Strip <think>...</think> blocks if present
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    # Try fenced ```json ... ``` first
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    candidates = [m.group(1)] if m else []
    # Also try outermost { ... }
    first_b = text.find("{")
    last_b = text.rfind("}")
    if first_b >= 0 and last_b > first_b:
        candidates.append(text[first_b:last_b + 1])
    candidates.append(text)

    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict) and isinstance(obj.get("tasks"), list) and obj["tasks"]:
                return obj
        except Exception:
            continue
    raise ValueError(f"Could not parse valid replan JSON from endpoint response: {text[:240]}")


def _stream_sse_chat(
    url: str,
    api_key: str,
    model: str,
    sys_msg: str,
    user_msg: str,
    *,
    on_thinking: Callable[[str], None] | None = None,
    cancel_evt: threading.Event | None = None,
    timeout: int = 150,
) -> str:
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
        "temperature": 0.2,
        "stream": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    parts: list[str] = []
    in_think = False
    if on_thinking:
        on_thinking(f"[{model}] Connected to {url} — streaming reasoning...\n")
    with opener.open(req, timeout=timeout) as resp:
        for raw_line in resp:
            if cancel_evt is not None and cancel_evt.is_set():
                if on_thinking:
                    on_thinking("\n[Cancelled by user]\n")
                raise RuntimeError("Replan cancelled by user")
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
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or choices[0].get("message") or {}
            rc = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if rc and on_thinking:
                on_thinking(str(rc))
            c = delta.get("content") or ""
            if c:
                cs = str(c)
                parts.append(cs)
                if on_thinking:
                    if "<think>" in cs:
                        in_think = True
                    if in_think:
                        on_thinking(cs)
                    if "</think>" in cs:
                        in_think = False
    return "".join(parts)


def _invoke_replan_endpoint(
    endpoint_id: str,
    sys_msg: str,
    user_msg: str,
    workspace: Path,
    client: FleetClient,
    *,
    model_override: str = "",
    on_thinking: Callable[[str], None] | None = None,
    cancel_evt: threading.Event | None = None,
) -> tuple[str, str]:
    """Call the user-selected endpoint with live thinking streaming and return (raw_text, model_used)."""
    ep_key = _canonical_ep_key(endpoint_id)
    st_data = client.store.read()
    m_ovr = str(model_override or "").strip()

    if ep_key in _AGY_EPS:
        from mcp_server.antigravity_bridge import find_agy_binary
        agy_bin = find_agy_binary()
        if not agy_bin:
            raise RuntimeError("Antigravity CLI (agy) is not available")
        sel_m = m_ovr or str((st_data.get("selected_models") or {}).get("antigravity") or "").strip()
        sel_e = str((st_data.get("selected_efforts") or {}).get("antigravity") or "").strip().lower()
        cmd = [agy_bin, "-p", f"{sys_msg}\n\n{user_msg}", "--output-format", "stream-json", "--disable-slash-commands", "--print-timeout", "150s"]
        if sel_m and sel_m.lower() not in ("default", "default (agy)"):
            cmd.extend(["--model", sel_m])
        from orchestrator.state import sanitize_effort_for_model

        safe_e = sanitize_effort_for_model("antigravity", sel_m, sel_e)
        if safe_e:
            cmd.extend(["--effort", safe_e])
        if on_thinking:
            on_thinking(f"[Antigravity / {sel_m or 'default'}] Starting analysis...\n")
        from mcp_server.verify_report import stream_subprocess_lines

        proc = subprocess.Popen(cmd, cwd=str(workspace), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False)
        chunks: list[str] = []
        final_res_box = {"val": ""}

        def _on_agy_replan_line(raw_ln: str) -> None:
            ln = raw_ln.strip()
            if not ln:
                return
            try:
                ev = json.loads(ln)
            except Exception:
                chunks.append(raw_ln)
                if on_thinking:
                    on_thinking(raw_ln)
                return
            if not isinstance(ev, dict):
                return
            for tk in ("thinking", "thought", "reasoning", "reasoning_content"):
                if isinstance(ev.get(tk), str) and ev[tk] and on_thinking:
                    on_thinking(ev[tk])
            msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            for item in (msg_obj.get("content") if isinstance(msg_obj.get("content"), list) else []):
                if not isinstance(item, dict):
                    continue
                it = str(item.get("type") or "").lower()
                if it in ("thinking", "thought", "reasoning") and on_thinking:
                    on_thinking(str(item.get("thinking") or item.get("text") or "") + "\n")
                elif it == "text":
                    chunks.append(str(item.get("text") or ""))
            if str(ev.get("type") or "").lower() == "result" and isinstance(ev.get("result"), str):
                final_res_box["val"] = ev["result"]
            elif isinstance(ev.get("delta"), dict):
                d = ev["delta"]
                if (d.get("thinking") or d.get("reasoning")) and on_thinking:
                    on_thinking(str(d.get("thinking") or d.get("reasoning")))
                if d.get("text") or d.get("content"):
                    chunks.append(str(d.get("text") or d.get("content")))

        _, was_aborted, timed_out = stream_subprocess_lines(
            proc, timeout_s=240.0, idle_timeout_s=90.0, abort_evt=cancel_evt, on_line=_on_agy_replan_line
        )
        if was_aborted:
            raise RuntimeError("Replan cancelled by user")
        if timed_out:
            raise RuntimeError("Antigravity replan timed out (idle >90s or >240s cap)")
        err_b = proc.stderr.read() if proc.stderr else b""
        err = (err_b.decode("utf-8", errors="replace") if isinstance(err_b, (bytes, bytearray)) else str(err_b)).strip()
        proc.wait(timeout=10)
        out = (final_res_box["val"] or "".join(chunks)).strip()
        if not out:
            raise RuntimeError(f"Antigravity returned empty output: {err[:240]}")
        return out, sel_m or "agy-cli"

    if ep_key in _CLOUD_EPS:
        info = (load_masters_config().get("masters") or {}).get(ep_key) or {}
        base_url = str(info.get("base_url") or "").rstrip("/")
        provider = str(info.get("provider") or ep_key).strip()
        model = m_ovr or str((st_data.get("selected_models") or {}).get(ep_key) or info.get("model") or ep_key).strip()
        effort = str((st_data.get("selected_efforts") or {}).get(ep_key) or "").strip().lower()
        api_key = str(info.get("api_key") or "").strip()
        if not api_key:
            env_map = {"nemotron": "NVIDIA_API_KEY", "openai": "OPENAI_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
            api_key = os.environ.get(env_map.get(ep_key, ""), "").strip()

        if base_url and api_key:
            raw = _stream_sse_chat(
                f"{base_url}/chat/completions", api_key, model, sys_msg, user_msg,
                on_thinking=on_thinking, cancel_evt=cancel_evt,
            )
            return raw, model

        # Fallback to opencode run for OAuth-backed providers (OpenAI, NVIDIA)
        from mcp_server.server import _find_opencode_bin
        oc_bin = _find_opencode_bin()
        if not oc_bin:
            raise RuntimeError(f"No API key and `opencode` CLI not found for '{ep_key}'")
        from orchestrator.state import sanitize_effort_for_model

        base_ref = model if (model.startswith("opencode/") or model.startswith(f"{provider}/{provider}/")) else f"{provider}/{model}"
        safe_effort = sanitize_effort_for_model(ep_key, model, effort)
        model_ref = f"{base_ref}#{safe_effort}" if safe_effort else base_ref
        if on_thinking:
            on_thinking(f"[{model_ref}] Streaming via opencode run...\n")
        from mcp_server.verify_report import stream_subprocess_lines

        def _run_replan_oc(mref: str) -> tuple[str, str, int]:
            proc = subprocess.Popen(
                [oc_bin, "run", "--standalone", "-m", mref, "--archived", "--format", "default", f"{sys_msg}\n\n{user_msg}"],
                cwd=str(workspace),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=False,
            )
            out_lines, was_aborted, timed_out = stream_subprocess_lines(
                proc, timeout_s=150.0, abort_evt=cancel_evt, on_line=on_thinking
            )
            if was_aborted:
                raise RuntimeError("Replan cancelled by user")
            if timed_out:
                raise RuntimeError(f"opencode run timed out (150s) for {mref}")
            err_b = proc.stderr.read() if proc.stderr else b""
            err_s = (err_b.decode("utf-8", errors="replace") if isinstance(err_b, (bytes, bytearray)) else str(err_b)).strip()
            proc.wait(timeout=10)
            return "".join(out_lines).strip(), err_s, int(proc.returncode or 0)

        out, err, rc = _run_replan_oc(model_ref)
        err_low = err.lower()
        if not out and rc != 0 and "#" in model_ref and ("variant unavailable" in err_low or "conflicts with --effort" in err_low):
            if on_thinking:
                on_thinking(f"[Variant/effort unavailable for {model_ref} — retrying with {base_ref}]\n")
            model_ref = base_ref
            out, err, rc = _run_replan_oc(model_ref)
        if not out:
            raise RuntimeError(f"opencode run failed for {model_ref}: {err[:240]}")
        return out, model

    # Local ZeroTier Ollama node
    nodes = client.get_all_nodes()
    node = next(
        (n for n in nodes if str(n.get("id") or "").lower() == ep_key or str(n.get("name") or "").lower() == ep_key),
        None,
    )
    if not node or not node.get("online") or not node.get("ollama_url"):
        raise RuntimeError(f"Local endpoint '{endpoint_id}' is offline or has no Ollama URL")
    loaded = list(node.get("loaded_models") or [])
    installed = list(node.get("installed_models") or [])
    model = m_ovr if (m_ovr and m_ovr in installed) else (loaded[0] if loaded else (installed[0] if installed else ""))
    if not model:
        raise RuntimeError(f"Local endpoint '{endpoint_id}' has no installed Ollama models")
    raw = _stream_sse_chat(
        str(node["ollama_url"]).rstrip("/") + "/v1/chat/completions",
        "ollama",
        model,
        sys_msg,
        user_msg,
        on_thinking=on_thinking,
        cancel_evt=cancel_evt,
    )
    return raw, model


def pick_best_replan_endpoint(
    preferred_ep: str = "auto",
    failed_ep_key: str = "",
    client: FleetClient | None = None,
) -> str:
    """Resolve 'auto' to the best available healthy online endpoint (openai -> agy-cli -> deepseek -> local),
    avoiding the just-failed endpoint when possible.
    """
    pref = str(preferred_ep or "auto").strip()
    if pref and pref.lower() != "auto":
        return pref
    fc = client or FleetClient()
    st = fc.store.read()
    en_online = st.get("enabled_online_endpoints") or {}
    fail_k = _canonical_ep_key(failed_ep_key)
    order = [
        ("openai", "openai"),
        ("antigravity", "agy-cli"),
        ("deepseek", "deepseek"),
        ("nemotron", "nemotron"),
    ]
    # Pass 1: healthy enabled endpoint different from failed_ep_key
    for st_k, ep_id in order:
        if en_online.get(st_k, True) and _canonical_ep_key(ep_id) != fail_k:
            return ep_id
    # Pass 2: fallback to any enabled online endpoint
    for st_k, ep_id in order:
        if en_online.get(st_k, True):
            return ep_id
    try:
        for n in fc.get_all_nodes(timeout=1.5):
            if n.get("online") and n.get("enabled_by_user") and n.get("ollama_status") == "active":
                return str(n.get("id") or "deepseek")
    except Exception:
        pass
    return "openai"


def append_auto_replan_log(
    workspace_dir: str | Path,
    *,
    parent_task_id: str,
    replan_depth: int,
    trigger_reason: str,
    analyzed_by: str,
    analysis: str,
    new_tasks: list[dict[str, Any]],
    old_endpoints: list[str],
) -> Path:
    """Append an auditable Markdown entry to `.fleet/reports/AUTO_REPLAN_LOG.md`."""
    p = Path(workspace_dir).resolve() / ".fleet" / "reports" / "AUTO_REPLAN_LOG.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
    header = "# Autonomous AI Replan Log\n\n" if not p.is_file() else ""
    lines = [
        f"## `{parent_task_id}` — AUTO-R{replan_depth} ({ts})",
        f"- **Trigger:** {trigger_reason}",
        f"- **Analyzed By:** `{analyzed_by}`",
        f"- **Previous Endpoint(s):** {', '.join(old_endpoints) or 'unassigned'}",
        f"- **Root-Cause Analysis:** {analysis}",
        "- **Replacement Subtasks:**",
    ]
    for nt in new_tasks:
        ep = nt.get("assigned_endpoint") or ((nt.get("assigned_endpoints") or [""])[0]) or "inherited"
        why = f" — {nt.get('endpoint_reason')}" if nt.get("endpoint_reason") else ""
        lines.append(f"  - `{nt.get('id')}` ({nt.get('title', '')}) → **`{ep}`**{why} · files: `{', '.join(nt.get('target_files') or [])}`")
    lines.append("")
    with p.open("a", encoding="utf-8") as fh:
        fh.write(header + "\n".join(lines) + "\n")
    return p


def analyze_and_replan_task(
    workspace_dir: str | Path,
    task_id: str,
    endpoint_id: str,
    *,
    client: FleetClient | None = None,
    user_guidance: str = "",
    model_override: str = "",
    apply_immediately: bool = False,
    auto_replanned: bool = False,
    auto_replan_reason: str = "",
    invoke_fn=None,
    on_thinking: Callable[[str], None] | None = None,
    cancel_evt: threading.Event | None = None,
) -> dict[str, Any]:
    """Analyze a failed task + its max-retried-failed report on the chosen endpoint,
    and optionally apply the optimized task/subtask breakdown to `.fleet/plan.json`.
    """
    ws = Path(workspace_dir).resolve()
    ps = PlanStore(ws)
    plan = ps.load_plan()
    if not plan:
        raise FileNotFoundError(f"No active plan at {ps.plan_path}")
    task = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == task_id), None)
    if not task:
        raise KeyError(f"Task '{task_id}' not found in plan")

    from mcp_server.executor import assess_context_truncation
    from mcp_server.verify_report import load_diagnosis_report

    scrap_rep = load_scrap_report(ws, task_id)
    verify_rep = load_verify_report(ws, task_id)
    abort_rep = load_abort_report(ws, task_id)
    diag_rep = load_diagnosis_report(ws, task_id)
    ctx_trunc = assess_context_truncation(
        ws,
        list(task.get("target_files") or []),
        list(task.get("context_files") or []),
    )
    fc = client or FleetClient()
    from mcp_server.capabilities import build_live_capability_manifest, format_capabilities_for_prompt
    ep_caps = format_capabilities_for_prompt(build_live_capability_manifest(fc))
    sys_msg, user_msg = build_replan_prompt(
        plan,
        task,
        scrap_rep,
        verify_rep,
        abort_rep,
        user_guidance=user_guidance,
        diagnosis_report=diag_rep,
        context_truncation=ctx_trunc,
        available_endpoints_summary=ep_caps,
    )
    resolved_ep = pick_best_replan_endpoint(
        endpoint_id,
        failed_ep_key=str(((task.get("assigned_endpoints") or [""])[0]) or ""),
        client=fc,
    )
    ep_key = _canonical_ep_key(resolved_ep)
    try:
        fc.store.update(active_tasks={ep_key: f"replan:{task_id}"})
    except Exception:
        pass
    try:
        if invoke_fn is not None:
            raw, model_used = invoke_fn(resolved_ep, sys_msg, user_msg, ws, fc)
        else:
            raw, model_used = _invoke_replan_endpoint(
                resolved_ep,
                sys_msg,
                user_msg,
                ws,
                fc,
                model_override=model_override,
                on_thinking=on_thinking,
                cancel_evt=cancel_evt,
            )
    finally:
        try:
            fc.store.update(active_tasks={ep_key: ""})
        except Exception:
            pass

    proposal = extract_replan_json(raw)
    proposed_tasks = list(proposal.get("tasks") or [])
    replan_warnings: list[str] = []
    for pt in proposed_tasks:
        pt_id = str(pt.get("id") or "subtask")
        pt_targets = list(pt.get("target_files") or [])
        pt_ctx = list(pt.get("context_files") or [])
        pt_ep = str(pt.get("assigned_endpoint") or ((pt.get("assigned_endpoints") or [""])[0]) or "").strip().lower()
        if len(pt_targets) > 2:
            replan_warnings.append(f"{pt_id}: {len(pt_targets)} target_files (>2) — risk of timeout on single turn")
        if pt_ep and pt_ep not in ("openai", "agy-cli", "antigravity", "agy", "nemotron", "nvidia"):
            sub_ctx = assess_context_truncation(ws, pt_targets, pt_ctx)
            if sub_ctx.get("truncated"):
                from mcp_server.executor import MAX_TOTAL_CONTEXT_CHARS
                cap_kb = max(1, MAX_TOTAL_CONTEXT_CHARS // 1000)
                replan_warnings.append(
                    f"{pt_id}: context_files exceed {cap_kb}KB direct-HTTP cap on `{pt_ep}` — consider `openai` or `agy-cli`"
                )
    result: dict[str, Any] = {
        "ok": True,
        "task_id": task_id,
        "endpoint": resolved_ep,
        "model": model_used,
        "analysis": str(proposal.get("analysis") or ""),
        "strategy": str(proposal.get("strategy") or ("split_subtasks" if len(proposed_tasks) > 1 else "optimize_single")),
        "tasks": proposed_tasks,
        "checklist": list(proposal.get("checklist") or []),
        "replan_warnings": replan_warnings,
    }
    if apply_immediately:
        updated_plan = ps.replace_task_with_subtasks(
            task_id,
            result["tasks"],
            result["checklist"],
            replan_summary=result["analysis"],
            replan_endpoint=f"{resolved_ep}:{model_used}".strip(":"),
            auto_replanned=auto_replanned,
            auto_replan_reason=auto_replan_reason,
        )
        result["applied"] = True
        result["new_task_ids"] = [t.get("id") for t in updated_plan.get("tasks", []) if t.get("replan_source_task") == task_id]
        if auto_replanned:
            new_depth = int(task.get("replan_depth") or 0) + 1
            log_p = append_auto_replan_log(
                ws,
                parent_task_id=task_id,
                replan_depth=new_depth,
                trigger_reason=auto_replan_reason or "auto_replan",
                analyzed_by=f"{resolved_ep}:{model_used}".strip(":"),
                analysis=result["analysis"],
                new_tasks=result["tasks"],
                old_endpoints=list(task.get("assigned_endpoints") or []),
            )
            result["auto_replan_log"] = str(log_p)
    return result


def _pick_diagnosis_fallback_endpoint(failed_ep_key: str, client: FleetClient) -> str:
    """Choose a fast healthy online endpoint when the task's own endpoint is timing out or quota-limited."""
    st = client.store.read()
    en_online = st.get("enabled_online_endpoints") or {}
    for cand in ("deepseek", "openai", "nemotron", "antigravity"):
        if cand != failed_ep_key and en_online.get(cand, True):
            return cand
    return failed_ep_key


def _deterministic_diagnosis(
    task: dict[str, Any],
    trigger_kind: str,
    streak_count: int,
    recent_errors: list[str],
    ctx_info: dict[str, Any],
    endpoint_id: str,
) -> dict[str, Any]:
    """Guaranteed fast fallback diagnosis if the LLM summary call itself fails."""
    joined = "\n".join(recent_errors[-5:]).lower()
    bullets: list[str] = []
    if "timed out" in joined or "timeout" in joined:
        cat = "ENDPOINT_LIMIT"
        rec = "SWITCH_ENDPOINT"
        bullets.append(f"Endpoint `{endpoint_id}` timed out {streak_count}× in a row before completing the task.")
        if len(task.get("target_files") or []) > 2:
            cat = "TOO_COMPLEX"
            rec = "SPLIT_TASK"
            bullets.append(f"Task asks for {len(task.get('target_files') or [])} target files in one turn, which exceeds a single 180s run.")
        fix = "Split into 2-3 smaller subtasks (<=2 target files each) or switch to a faster endpoint (e.g. OpenAI GPT / DeepSeek DGX)."
    elif "reasoning_budget_exhausted" in joined or "missing target file blocks" in joined or "missing required target file blocks" in joined:
        cat = "MISSING_CONTEXT" if ctx_info.get("truncated") else "TOO_COMPLEX"
        rec = "SWITCH_ENDPOINT" if ctx_info.get("truncated") else "SPLIT_TASK"
        bullets.append(f"Endpoint `{endpoint_id}` failed {streak_count}× without emitting `===FILE: ...===` blocks (exhausted thinking/output tokens).")
        if ctx_info.get("truncated"):
            bad = list(ctx_info.get("truncated_files") or []) + list(ctx_info.get("dropped_files") or [])
            bullets.append(f"Context files exceeded prompt cap and were truncated/dropped: {', '.join(bad[:5])}.")
        fix = "Trim context_files, switch to an agentic tool-enabled endpoint (OpenAI GPT / Antigravity), or split the task."
    elif "variant unavailable" in joined or "conflicts with --effort" in joined:
        cat = "ENDPOINT_LIMIT"
        rec = "SWITCH_ENDPOINT"
        bullets.append("Selected model/effort combination is unsupported by the provider CLI.")
        fix = "Reset endpoint effort to 'default' or pick a supported effort tier."
    elif any(k in joined for k in ("missing datasheet", "no such file", "filenotfounderror", "not found in libs", "unresolved symbol", "pinout")):
        cat = "MISSING_REFERENCE"
        rec = "RAISE_ISSUE"
        bullets.append("Task appears to be missing a required reference file, datasheet, or library symbol.")
        fix = "Attach the missing reference file/datasheet or resolve the Issue so the worker can resume without replanning."
    else:
        cat = "AMBIGUOUS_PROMPT" if streak_count >= 5 else "CODE_BUG"
        rec = "CLARIFY_PROMPT" if streak_count >= 5 else "FIX_BUG"
        sample = (recent_errors[-1] if recent_errors else str(task.get("last_error") or ""))[:200]
        bullets.append(f"Task hit the same verification failure {streak_count}× in a row: {sample}")
        if ctx_info.get("truncated"):
            bullets.append("Some context_files were truncated in the prompt, which may hide required interfaces.")
        fix = "Address the raised Issue, fix the specific verification bug, or adjust prompt/verify_cmd. Use Replan only if the task is genuinely TOO_COMPLEX."
    return {
        "trigger_kind": trigger_kind,
        "streak_count": int(streak_count),
        "category": cat,
        "recommended_action": rec,
        "summary_bullets": bullets,
        "suggested_fix": fix,
        "context_truncated": bool(ctx_info.get("truncated")),
        "truncated_files": list(ctx_info.get("truncated_files") or []) + list(ctx_info.get("dropped_files") or []),
        "analyzed_by": f"heuristic ({endpoint_id})",
    }


def diagnose_repeated_failure(
    workspace_dir: str | Path,
    task: dict[str, Any],
    *,
    endpoint_id: str,
    trigger_kind: str,
    streak_count: int,
    recent_errors: list[str],
    client: FleetClient | None = None,
    invoke_fn=None,
) -> dict[str, Any]:
    """Analyze a repeated failure (2x infra or 5x same code error) using the same endpoint
    (with automatic fallback if that endpoint is timing out/quota-limited) and save
    `.fleet/reports/<tid>.diagnosis.json`.
    """
    from mcp_server.executor import assess_context_truncation
    from mcp_server.verify_report import read_thinking_log, write_diagnosis_report

    ws = Path(workspace_dir).resolve()
    tid = str(task.get("id") or "task")
    targets = list(task.get("target_files") or [])
    contexts = list(task.get("context_files") or [])
    ctx_info = assess_context_truncation(ws, targets, contexts)
    fallback = _deterministic_diagnosis(task, trigger_kind, streak_count, recent_errors, ctx_info, endpoint_id)

    fc = client or FleetClient()
    ep_key = _canonical_ep_key(endpoint_id)
    joined_err = "\n".join(recent_errors[-5:]).lower()
    # Use the SAME endpoint unless that endpoint itself is timing out / quota-exhausted / unreachable
    diag_ep = endpoint_id
    if any(k in joined_err for k in ("timed out", "timeout", "quota", "429", "connection refused", "variant unavailable")):
        diag_ep = _pick_diagnosis_fallback_endpoint(ep_key, fc)

    thinking_tail = read_thinking_log(ws, tid, tail_chars=2400)
    sys_msg = (
        "You are a concise engineering failure diagnostician. A pipeline task failed repeatedly with the same error.\n"
        "Return ONLY valid JSON (no markdown outside JSON) with this exact schema:\n"
        "{\n"
        '  "category": "TOO_COMPLEX" | "AMBIGUOUS_PROMPT" | "MISSING_REFERENCE" | "MISSING_INPUT" | "MISSING_STEP" | "TOOL_OR_MCP_MISSING" | "FATAL_CONFLICT" | "ENDPOINT_LIMIT" | "CODE_BUG",\n'
        '  "summary_bullets": ["2 to 4 crisp plain-English bullets explaining the exact root cause"],\n'
        '  "recommended_action": "RAISE_ISSUE" | "CLARIFY_PROMPT" | "ADD_OR_TRIM_CONTEXT" | "FIX_BUG" | "SWITCH_ENDPOINT" | "SPLIT_TASK",\n'
        '  "suggested_fix": "1-2 concrete sentences telling the user what to provide, fix, or change. Reserve SPLIT_TASK strictly for TOO_COMPLEX tasks."\n'
        "}"
    )
    user_msg = (
        f"TASK ID: {tid} — {task.get('title', '')}\n"
        f"TRIGGER: {trigger_kind} ({streak_count}x consecutive identical failures on endpoint `{endpoint_id}`)\n"
        f"TARGET FILES ({len(targets)}): {', '.join(targets) or 'none'}\n"
        f"CONTEXT FILES ({len(contexts)}): {', '.join(contexts) or 'none'}\n"
        f"CONTEXT TRUNCATION CHECK: {json.dumps(ctx_info)}\n"
        f"VERIFY_CMD: {task.get('verify_cmd', '')}\n\n"
        f"TASK INSTRUCTION:\n{str(task.get('instruction') or '')[:1800]}\n\n"
        f"LAST {len(recent_errors[-5:])} ERROR TAILS:\n"
        + "\n---\n".join(str(e)[:450] for e in recent_errors[-5:])
        + (f"\n\nRECENT THINKING TRACE TAIL:\n{thinking_tail[-1800:]}" if thinking_tail else "")
    )

    diag = dict(fallback)
    try:
        if invoke_fn is not None:
            raw, model_used = invoke_fn(diag_ep, sys_msg, user_msg, ws, fc)
        else:
            raw, model_used = _invoke_replan_endpoint(diag_ep, sys_msg, user_msg, ws, fc)
        text = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.DOTALL | re.IGNORECASE).strip()
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
        cands = [m.group(1)] if m else []
        fb, lb = text.find("{"), text.rfind("}")
        if fb >= 0 and lb > fb:
            cands.append(text[fb:lb + 1])
        cands.append(text)
        parsed: dict[str, Any] | None = None
        for c in cands:
            try:
                obj = json.loads(c)
                if isinstance(obj, dict) and (obj.get("summary_bullets") or obj.get("suggested_fix")):
                    parsed = obj
                    break
            except Exception:
                continue
        if parsed:
            cat = str(parsed.get("category") or fallback["category"]).upper().strip()
            rec = str(parsed.get("recommended_action") or fallback["recommended_action"]).upper().strip()
            bullets = [str(b).strip() for b in (parsed.get("summary_bullets") or []) if str(b).strip()][:5]
            diag.update({
                "category": cat,
                "recommended_action": rec,
                "summary_bullets": bullets or fallback["summary_bullets"],
                "suggested_fix": str(parsed.get("suggested_fix") or fallback["suggested_fix"]).strip(),
                "analyzed_by": f"{diag_ep}:{model_used}".strip(":"),
            })
    except Exception:
        pass

    return write_diagnosis_report(ws, tid, diag)
