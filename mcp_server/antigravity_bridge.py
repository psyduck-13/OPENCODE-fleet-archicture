"""Escalation bridge between OpenCode Fleet v2 and Google Antigravity.

Supports two official, zero-hack backends (in priority order):
  1. **Antigravity CLI (`agy -p`)** — PRIMARY for Google AI Pro / Ultra / Workspace
     subscriptions. Keeps all authentication inside `agy`; never reads or passes
     OAuth tokens. Includes quota-cooldown detection so rate-limited calls fail fast.
  2. **Antigravity Python SDK (`google-antigravity`)** — OPTIONAL fallback when
     `agy` is not installed and `GEMINI_API_KEY` is configured.

Core Fleet v2 stays zero-dependency: reuses FleetExecutor's workspace path
validation, context budget, hardened `extract_files()`, per-workspace verify
lock, and atomic file commit.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from mcp_server.executor import (
    _atomic_write_text,
    _build_context_blobs,
    _get_workspace_lock,
    _log_failed_response,
    _run_verify,
    _validate_rel_path,
    extract_files,
)

_SYSTEM_INSTRUCTIONS = (
    "You are an escalation software engineering specialist for OpenCode Fleet v2. "
    "Output ONLY complete file contents using this exact delimiter format:\n"
    "===FILE: src/example.js===\n"
    "export const ok = true;\n"
    "===END_FILE===\n"
    "Do not omit ===FILE: ...=== or ===END_FILE===. Do not wrap markers in commentary."
)

_QUOTA_MARKERS = ("quota", "rate limit", "rate_limit", "429", "exhausted", "cooldown", "limit reached")
_COOLDOWN_LOCK = threading.Lock()
_COOLDOWN_UNTIL = 0.0
_DEFAULT_COOLDOWN_S = 60.0


def find_agy_binary() -> str:
    env_bin = os.environ.get("FLEET_AGY_BIN", "").strip()
    if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("agy")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "agy",
        Path.home() / ".antigravity" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return ""


def _remaining_cooldown() -> float:
    with _COOLDOWN_LOCK:
        return max(0.0, _COOLDOWN_UNTIL - time.monotonic())


def _trip_cooldown(seconds: float = _DEFAULT_COOLDOWN_S) -> None:
    global _COOLDOWN_UNTIL
    with _COOLDOWN_LOCK:
        _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, time.monotonic() + max(5.0, float(seconds)))


def _reset_cooldown() -> None:
    global _COOLDOWN_UNTIL
    with _COOLDOWN_LOCK:
        _COOLDOWN_UNTIL = 0.0


def _looks_like_quota_error(text: str) -> bool:
    low = (text or "").lower()
    return any(tok in low for tok in _QUOTA_MARKERS)


def agy_usage(timeout_s: float = 10.0) -> dict[str, Any]:
    """Query live quota percentages from `agy usage` (cached/polled every ~60s)."""
    agy_bin = find_agy_binary()
    if not agy_bin:
        return {}
    try:
        proc = subprocess.run(
            [agy_bin, "usage"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except Exception:
        return {}
    import re
    out: dict[str, Any] = {}
    for line in text.splitlines():
        m = re.search(r"(Gemini Models|Claude and GPT models)\s+(Weekly Limit Remaining|Five Hour Limit Remaining)\s+(\d+)%", line, re.I)
        if not m:
            continue
        group = "gemini" if "gemini" in m.group(1).lower() else "claude_gpt"
        window = "week" if "weekly" in m.group(2).lower() else "5h"
        out[f"{group}_{window}_avail"] = max(0, min(100, int(m.group(3))))
    if "gemini_5h_avail" in out:
        out["5h_avail"] = out["gemini_5h_avail"]
    if "gemini_week_avail" in out:
        out["week_avail"] = out["gemini_week_avail"]
    return out


def sdk_status() -> dict[str, Any]:
    """Return non-fatal availability info for both `agy` CLI (Pro/sub) and Python SDK (API key)."""
    agy_bin = find_agy_binary()
    try:
        sdk_installed = importlib.util.find_spec("google.antigravity") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        sdk_installed = False
    api_key_set = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    cooldown_s = round(_remaining_cooldown(), 1)

    if agy_bin:
        backend = "agy-cli"
        available = cooldown_s <= 0
        msg = (
            f"Ready via agy CLI ({agy_bin})"
            if available
            else f"agy CLI in quota cooldown ({cooldown_s}s remaining)"
        )
    elif sdk_installed and api_key_set:
        backend = "antigravity-sdk"
        available = True
        msg = "Ready via google-antigravity SDK (GEMINI_API_KEY)"
    else:
        backend = "none"
        available = False
        msg = (
            "Antigravity bridge not ready — install & sign in to `agy` CLI "
            "(uses your Google AI Pro subscription), or set FLEET_AGY_BIN."
        )

    return {
        "available": available,
        "backend": backend,
        "agy_cli": agy_bin,
        "agy_installed": bool(agy_bin),
        "sdk_installed": sdk_installed,
        "api_key_set": api_key_set,
        "cooldown_remaining_s": cooldown_s,
        "message": msg,
    }


def _run_agy_cli(
    agy_bin: str,
    prompt: str,
    system_instructions: str,
    timeout_s: float,
    workspace: Path | None = None,
    task_id: str = "",
    abort_evt: Any = None,
) -> str:
    from mcp_server.verify_report import append_thinking

    full_prompt = f"{system_instructions}\n\n{prompt}"
    t_sec = max(10, int(timeout_s))
    cmd = [
        agy_bin,
        "-p",
        full_prompt,
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--print-timeout",
        f"{t_sec}s",
    ]
    model = os.environ.get("FLEET_AGY_MODEL", "").strip()
    if not model:
        try:
            from orchestrator.state import FleetStateStore
            model = str((FleetStateStore().read().get("selected_models") or {}).get("antigravity") or "").strip()
        except Exception:
            model = ""
    if model and model.lower() not in ("default", "default (agy)"):
        cmd.extend(["--model", model])
    effort = os.environ.get("FLEET_AGY_EFFORT", "").strip().lower()
    if not effort:
        try:
            from orchestrator.state import FleetStateStore
            effort = str((FleetStateStore().read().get("selected_efforts") or {}).get("antigravity") or "").strip().lower()
        except Exception:
            effort = ""
    # Sanitize effort against model capabilities (strips --effort for fixed-tier models and clamps 'max' -> 'xhigh')
    from orchestrator.state import sanitize_effort_for_model

    effort = sanitize_effort_for_model("antigravity", model, effort)
    if effort:
        cmd.extend(["--effort", effort])

    if workspace and task_id:
        append_thinking(
            workspace,
            task_id,
            f"[Antigravity / {model or 'default'} ({effort or 'default'})] Streaming live...\n",
        )

    from mcp_server.executor import _record_node_tok_s
    from mcp_server.verify_report import stream_subprocess_lines

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
    )
    text_chunks: list[str] = []
    final_res_box = {"val": ""}
    t_agy0 = time.monotonic()
    agy_stat = {"chars": 0, "last_ts": t_agy0}

    def _bump_agy_toks(s: str) -> None:
        if not s:
            return
        agy_stat["chars"] += len(s)
        now_m = time.monotonic()
        if agy_stat["chars"] > 0 and (now_m - agy_stat["last_ts"]) >= 1.2:
            _record_node_tok_s("antigravity", model or "agy-cli", max(1, agy_stat["chars"] // 4), max(0.05, now_m - t_agy0))
            agy_stat["last_ts"] = now_m

    def _on_agy_line(raw_line: str) -> None:
        ln = raw_line.strip()
        if not ln:
            return
        try:
            ev = json.loads(ln)
        except Exception:
            text_chunks.append(raw_line)
            _bump_agy_toks(raw_line)
            if workspace and task_id and not ln.startswith("===FILE:") and not ln.startswith("===END_FILE==="):
                append_thinking(workspace, task_id, raw_line)
            return
        if not isinstance(ev, dict):
            return
        ev_type = str(ev.get("type") or "").lower()
        for tk in ("thinking", "thought", "reasoning", "reasoning_content"):
            tv = ev.get(tk)
            if isinstance(tv, str) and tv:
                _bump_agy_toks(tv)
                if workspace and task_id:
                    append_thinking(workspace, task_id, tv)
        msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        content_items = msg_obj.get("content") if isinstance(msg_obj.get("content"), list) else []
        for item in content_items:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").lower()
            if itype in ("thinking", "thought", "reasoning"):
                txt = str(item.get("thinking") or item.get("text") or "")
                if txt:
                    _bump_agy_toks(txt)
                    if workspace and task_id:
                        append_thinking(workspace, task_id, txt + ("\n" if not txt.endswith("\n") else ""))
            elif itype == "text":
                txt = str(item.get("text") or "")
                if txt:
                    text_chunks.append(txt)
                    _bump_agy_toks(txt)
            elif itype == "tool_use" and workspace and task_id:
                append_thinking(workspace, task_id, f"[tool] {item.get('name', 'tool')}\n")
        if ev_type in ("thinking", "thought", "reasoning") and ev.get("text"):
            t_v = str(ev.get("text") or "")
            _bump_agy_toks(t_v)
            if workspace and task_id:
                append_thinking(workspace, task_id, t_v)
        if ev_type == "result" and isinstance(ev.get("result"), str):
            final_res_box["val"] = ev["result"]
            _bump_agy_toks(ev["result"])
        elif isinstance(ev.get("delta"), dict):
            d = ev["delta"]
            dt = str(d.get("thinking") or d.get("reasoning") or "")
            if dt:
                _bump_agy_toks(dt)
                if workspace and task_id:
                    append_thinking(workspace, task_id, dt)
            dc = str(d.get("text") or d.get("content") or "")
            if dc:
                text_chunks.append(dc)
                _bump_agy_toks(dc)
        elif isinstance(ev.get("text"), str) and ev_type not in ("thinking", "thought", "reasoning"):
            text_chunks.append(ev["text"])
            _bump_agy_toks(ev["text"])

    _, was_aborted, timed_out = stream_subprocess_lines(
        proc, timeout_s=float(max(300, t_sec + 15)), idle_timeout_s=90.0, abort_evt=abort_evt, on_line=_on_agy_line
    )
    if agy_stat["chars"] > 0:
        _record_node_tok_s("antigravity", model or "agy-cli", max(1, agy_stat["chars"] // 4), max(0.05, time.monotonic() - t_agy0))
    if was_aborted:
        if workspace and task_id:
            append_thinking(workspace, task_id, "\n[Abort requested by user — terminated agy subprocess]\n")
        raise RuntimeError("Aborted by user")
    if timed_out:
        raise RuntimeError(f"agy timed out after {t_sec}s")
    err_b = proc.stderr.read() if proc.stderr else b""
    stderr = (err_b.decode("utf-8", errors="replace") if isinstance(err_b, (bytes, bytearray)) else str(err_b)).strip()
    proc.wait(timeout=10)
    stdout = (final_res_box["val"] or "".join(text_chunks)).strip()
    if proc.returncode != 0:
        if _looks_like_quota_error(stderr) or _looks_like_quota_error(stdout):
            _trip_cooldown()
        detail = (stderr or stdout or f"agy exited with code {proc.returncode}")[:600]
        raise RuntimeError(detail)
    if not stdout:
        if _looks_like_quota_error(stderr):
            _trip_cooldown()
        raise RuntimeError(f"agy returned empty output. stderr={stderr[:400]}")
    return stdout


async def _run_agent_chat(prompt: str, system_instructions: str, timeout_s: float) -> str:
    from google.antigravity import Agent, LocalAgentConfig  # type: ignore[import-not-found]

    # Default read-only config for safety; Fleet applies verified files atomically itself.
    config = LocalAgentConfig(system_instructions=system_instructions)
    chunks: list[str] = []

    async def _invoke() -> str:
        async with Agent(config) as agent:
            response = await agent.chat(prompt)
            async for token in response:
                chunks.append(str(token))
        return "".join(chunks)

    return await asyncio.wait_for(_invoke(), timeout=max(5.0, float(timeout_s)))


class AntigravityBridge:
    """Escalates failed/complex tasks to Antigravity (`agy -p` CLI first, SDK fallback)."""

    def __init__(
        self,
        runner_fn: Callable[[str, str, float], str] | None = None,
        provider_label: str = "agy-cli",
    ) -> None:
        self._runner_fn = runner_fn
        self._provider_label = provider_label

    def escalate_task(
        self,
        instruction: str,
        workspace_dir: str,
        target_files: list[str],
        context_files: list[str] | None = None,
        verify_cmd: str = "",
        last_error: str = "",
        task_id: str = "escalated-task",
        auto_apply: bool = True,
        timeout_s: float = 180.0,
        abort_evt: Any = None,
    ) -> dict[str, Any]:
        workspace = Path(workspace_dir).resolve()
        if not workspace.is_dir():
            return {"status": "error", "error": f"Workspace not found: {workspace}"}
        try:
            clean_targets = [_validate_rel_path(p, workspace) for p in target_files]
            clean_context = [_validate_rel_path(p, workspace) for p in (context_files or [])]
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        backend = self._provider_label
        agy_bin = ""
        if self._runner_fn is None:
            st = sdk_status()
            if not st["available"]:
                return {"status": "unavailable", "task_id": task_id, "error": st["message"], **st}
            backend = st["backend"]
            agy_bin = st["agy_cli"]

        from mcp_server.issues import FATAL_TYPES, WORKER_ISSUE_PROMPT_INSTRUCTIONS, parse_issue_block

        if backend == "agy-cli":
            # Avoid truncating context unnecessarily for agentic CLI — give full blobs when small, file paths when large
            from mcp_server.executor import assess_context_truncation
            c_info = assess_context_truncation(workspace, clean_targets, clean_context)
            if c_info.get("truncated"):
                ctx_section = (
                    "CONTEXT FILES (read directly from workspace disk so nothing is truncated):\n"
                    + "\n".join(f"- {rel}" for rel in list(dict.fromkeys(clean_targets + clean_context)))
                )
            else:
                blobs = _build_context_blobs(workspace, clean_targets, clean_context)
                ctx_section = ("CONTEXT FILES:\n" + "\n\n".join(blobs)) if blobs else ""
            prompt = (
                f"TASK:\n{instruction}\n\n"
                f"TARGET FILES TO WRITE: {', '.join(clean_targets)}\n\n"
                "You may either output complete file contents strictly as:\n"
                "===FILE: relative/path===\n<complete content>\n===END_FILE===\n"
                "OR write/update the target files directly on disk.\n\n"
                + WORKER_ISSUE_PROMPT_INSTRUCTIONS + "\n\n"
                + ctx_section
            )
        else:
            blobs = _build_context_blobs(workspace, clean_targets, clean_context)
            prompt = (
                f"TASK:\n{instruction}\n\n"
                f"TARGET FILES TO WRITE: {', '.join(clean_targets)}\n\n"
                + WORKER_ISSUE_PROMPT_INSTRUCTIONS + "\n\n"
                "Format EVERY output file strictly as:\n"
                "===FILE: relative/path===\n<complete content>\n===END_FILE===\n\n"
                + ("CONTEXT FILES:\n" + "\n\n".join(blobs) if blobs else "")
            )
        if last_error:
            prompt += f"\n\nPREVIOUS WORKER FAILURE — FIX THESE ISSUES:\n{last_error[:1600]}"

        import hashlib as _hashlib
        ws_resolved = workspace.resolve()
        pre_hashes: dict[str, str | None] = {}
        pre_bytes: dict[str, bytes | None] = {}
        for rel in clean_targets:
            fp = workspace / rel
            if fp.is_symlink():
                return {"status": "error", "task_id": task_id, "error": f"Refusing symlink target: {rel}"}
            if fp.is_file() and fp.resolve().is_relative_to(ws_resolved):
                raw_b = fp.read_bytes()
                pre_hashes[rel] = _hashlib.sha256(raw_b).hexdigest()
                pre_bytes[rel] = raw_b
            else:
                pre_hashes[rel] = None
                pre_bytes[rel] = None

        t0 = time.monotonic()
        try:
            if self._runner_fn is not None:
                raw_text = self._runner_fn(prompt, _SYSTEM_INSTRUCTIONS, timeout_s)
            elif backend == "agy-cli":
                raw_text = _run_agy_cli(
                    agy_bin,
                    prompt,
                    _SYSTEM_INSTRUCTIONS,
                    timeout_s,
                    workspace=workspace,
                    task_id=task_id,
                    abort_evt=abort_evt,
                )
            else:
                raw_text = asyncio.run(_run_agent_chat(prompt, _SYSTEM_INSTRUCTIONS, timeout_s))
        except Exception as exc:
            return {
                "status": "error",
                "task_id": task_id,
                "provider": backend,
                "elapsed_s": round(time.monotonic() - t0, 2),
                "cooldown_remaining_s": round(_remaining_cooldown(), 1),
                "error": f"{type(exc).__name__}: {exc}",
            }

        elapsed = round(time.monotonic() - t0, 2)
        extracted = extract_files(raw_text, clean_targets)
        generated = {p: extracted[p] for p in clean_targets if p in extracted}
        # Accept target files written directly to disk by agentic `agy-cli` tool calls (strictly symlink-safe)
        if backend == "agy-cli":
            for rel in clean_targets:
                if rel in generated:
                    continue
                fp = workspace / rel
                if fp.is_symlink():
                    continue
                if fp.is_file() and fp.resolve().is_relative_to(ws_resolved) and fp.stat().st_size > 0:
                    cur_h = _hashlib.sha256(fp.read_bytes()).hexdigest()
                    if pre_hashes.get(rel) != cur_h:
                        generated[rel] = fp.read_text(encoding="utf-8", errors="replace")
        missing = [p for p in clean_targets if p not in generated]
        issue = parse_issue_block(raw_text)
        if issue is not None and (missing or not generated):
            if auto_apply and generated:
                ws_lock = _get_workspace_lock(workspace)
                with ws_lock:
                    for rel, content in generated.items():
                        _atomic_write_text(workspace / rel, content)
            iss_status = "blocked_fatal" if issue["type"] in FATAL_TYPES else "needs_input"
            return {
                "status": iss_status,
                "task_id": task_id,
                "provider": backend,
                "elapsed_s": elapsed,
                "issue": issue,
                "partial_files": sorted(generated.keys()),
                "error_type": issue["type"],
                "error": f"[{issue['type']}] {issue['title']} — Needed: {issue['needed']}",
            }
        if missing and not (abort_evt is not None and abort_evt.is_set()):
            # Fast 1-shot formatting retry on missing ===FILE:=== markers before giving up
            try:
                fmt_prompt = (
                    prompt
                    + f"\n\nFORMAT ERROR: Your previous response omitted required ===FILE: ...=== delimiters for: "
                    f"{', '.join(missing)}. Output ONLY the complete file(s) using exact markers:\n"
                    + "\n".join(f"===FILE: {p}===\n<complete content>\n===END_FILE===" for p in missing)
                )
                r_to = min(90.0, float(timeout_s))
                if self._runner_fn is not None:
                    r_raw = self._runner_fn(fmt_prompt, _SYSTEM_INSTRUCTIONS, r_to)
                elif backend == "agy-cli":
                    r_raw = _run_agy_cli(
                        agy_bin,
                        fmt_prompt,
                        _SYSTEM_INSTRUCTIONS,
                        r_to,
                        workspace=workspace,
                        task_id=task_id,
                        abort_evt=abort_evt,
                    )
                else:
                    r_raw = asyncio.run(_run_agent_chat(fmt_prompt, _SYSTEM_INSTRUCTIONS, r_to))
                r_ext = extract_files(r_raw, clean_targets)
                for p in missing:
                    if p in r_ext:
                        generated[p] = r_ext[p]
                missing = [p for p in clean_targets if p not in generated]
            except Exception:
                pass
        if missing:
            log_path = _log_failed_response(task_id, 1, backend, backend, raw_text)
            return {
                "status": "missing_files",
                "task_id": task_id,
                "provider": backend,
                "elapsed_s": elapsed,
                "error": f"Missing required target file blocks: {', '.join(missing)}",
                "raw_log": log_path,
            }

        ws_lock = _get_workspace_lock(workspace)
        with ws_lock:
            ok, verify_out = _run_verify(workspace, generated, verify_cmd)
            if ok and auto_apply:
                for rel, content in generated.items():
                    _atomic_write_text(workspace / rel, content)
            elif not ok and backend == "agy-cli":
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
            "task_id": task_id,
            "provider": backend,
            "model": backend,
            "applied": bool(ok and auto_apply),
            "verified_in_dispatch": True,
            "files": clean_targets,
            "elapsed_s": elapsed,
            "verify_output": verify_out,
        }

    def review_check(
        self,
        description: str,
        workspace_dir: str,
        check_id: str = "chk",
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        """Run a semantic verification check via `agy-cli` and parse explicit PASSED/FAILED."""
        backend = self._provider_label
        agy_bin = ""
        if self._runner_fn is None:
            st = sdk_status()
            if not st["available"] or st["backend"] != "agy-cli":
                return {
                    "status": "manual_review",
                    "check_id": check_id,
                    "provider": backend,
                    "evidence": st.get("message", "agy-cli unavailable"),
                }
            agy_bin = st["agy_cli"]

        sys_inst = (
            "You are a strict QA verifier. Start your response with EXACTLY one word on line 1: "
            "PASSED or FAILED, followed by concise evidence."
        )
        prompt = f"WORKSPACE: {workspace_dir}\nCHECK TO VERIFY: {description}\n"
        t0 = time.monotonic()
        try:
            raw = (
                self._runner_fn(prompt, sys_inst, timeout_s)
                if self._runner_fn is not None
                else _run_agy_cli(agy_bin, prompt, sys_inst, timeout_s)
            )
        except Exception as exc:
            return {
                "status": "manual_review",
                "check_id": check_id,
                "provider": backend,
                "elapsed_s": round(time.monotonic() - t0, 2),
                "evidence": f"{type(exc).__name__}: {exc}"[:600],
            }

        first_line = (raw.strip().splitlines() or [""])[0].strip().upper()
        if first_line.startswith("PASSED"):
            verdict = "passed"
        elif first_line.startswith("FAILED"):
            verdict = "failed"
        else:
            verdict = "manual_review"
        return {
            "status": verdict,
            "check_id": check_id,
            "provider": backend,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "evidence": raw.strip()[:600],
        }
