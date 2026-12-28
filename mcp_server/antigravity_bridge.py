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


def _run_agy_cli(agy_bin: str, prompt: str, system_instructions: str, timeout_s: float) -> str:
    full_prompt = f"{system_instructions}\n\n{prompt}"
    t_sec = max(10, int(timeout_s))
    cmd = [
        agy_bin,
        "-p",
        full_prompt,
        "--output-format",
        "text",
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
    if effort in ("low", "medium", "high", "xhigh", "max"):
        cmd.extend(["--effort", effort])
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=t_sec + 15,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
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

        blobs = _build_context_blobs(workspace, clean_targets, clean_context)
        prompt = (
            f"TASK:\n{instruction}\n\n"
            f"TARGET FILES TO WRITE: {', '.join(clean_targets)}\n\n"
            "Format EVERY output file strictly as:\n"
            "===FILE: relative/path===\n<complete content>\n===END_FILE===\n\n"
            + ("CONTEXT FILES:\n" + "\n\n".join(blobs) if blobs else "")
        )
        if last_error:
            prompt += f"\n\nPREVIOUS WORKER FAILURE — FIX THESE ISSUES:\n{last_error[:1600]}"

        t0 = time.monotonic()
        try:
            if self._runner_fn is not None:
                raw_text = self._runner_fn(prompt, _SYSTEM_INSTRUCTIONS, timeout_s)
            elif backend == "agy-cli":
                raw_text = _run_agy_cli(agy_bin, prompt, _SYSTEM_INSTRUCTIONS, timeout_s)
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
        missing = [p for p in clean_targets if p not in generated]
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

        return {
            "status": "passed" if ok else "verify_failed",
            "task_id": task_id,
            "provider": backend,
            "model": backend,
            "applied": bool(ok and auto_apply),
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
