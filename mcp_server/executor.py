"""Execution Engine for Fleet v2:
  - Dispatches tasks to enabled + orchestrator-unlocked Ollama nodes
  - Strict workspace path safety (blocks traversal & paths outside workspace_dir)
  - Automated verify -> feedback-retry -> switch-model/node -> escalate-to-master loop
  - Claims/releases nodes live so node widgets display who is using each machine
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from typing import Any, Callable

from orchestrator.fleet_client import FleetClient
from orchestrator.state import atomic_write_json, load_json_safe

_NODE_STATS_LOCK = threading.Lock()
_NODE_STATS_PATH = Path.home() / ".config" / "fleet-v2" / "node_stats.json"
_ABORT_FLAG_PATH = Path.home() / ".config" / "fleet-v2" / "abort.flag"


def _record_node_tok_s(node_id: str, model: str, completion_tokens: int, elapsed_s: float) -> float:
    tok_s = round(completion_tokens / max(0.05, elapsed_s), 1)
    if not node_id or tok_s <= 0:
        return tok_s
    with _NODE_STATS_LOCK:
        data = load_json_safe(_NODE_STATS_PATH, {})
        if not isinstance(data, dict):
            data = {}
        data[node_id] = {
            "tok_s": tok_s,
            "completion_tokens": int(completion_tokens),
            "elapsed_s": round(elapsed_s, 2),
            "model": model,
            "updated_at": time.time(),
        }
        try:
            atomic_write_json(_NODE_STATS_PATH, data)
        except Exception:
            pass
    return tok_s


def _validate_rel_path(raw: str, workspace: Path) -> str:
    s = str(raw).strip().replace("\\", "/")
    if not s or "\x00" in s:
        raise ValueError(f"Invalid path: {raw!r}")
    p = Path(s)
    if p.is_absolute():
        resolved = p.resolve()
        ws = workspace.resolve()
        if not resolved.is_relative_to(ws):
            raise ValueError(f"Unsafe path outside workspace: {raw!r}")
        return resolved.relative_to(ws).as_posix()
    resolved = (workspace / p).resolve()
    if not resolved.is_relative_to(workspace.resolve()):
        raise ValueError(f"Path traversal blocked: {raw!r}")
    return resolved.relative_to(workspace.resolve()).as_posix()


def extract_files(text: str, target_files: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    pat = re.compile(r"===\s*FILE:\s*([^\n=]+?)\s*===\s*\n(.*?)===\s*END_FILE\s*===", re.DOTALL)
    for m in pat.finditer(text):
        rel = m.group(1).strip().strip("`\"'")
        body = m.group(2)
        fenced = re.fullmatch(r"\s*```[a-zA-Z0-9_+-]*\n(.*?)\n```\s*", body, re.DOTALL)
        if fenced:
            body = fenced.group(1)
        found[rel] = body.rstrip() + "\n"
    if found:
        return found
    if len(target_files) == 1:
        fences = re.findall(r"```[a-zA-Z0-9_+-]*\n(.*?)\n```", text, re.DOTALL)
        if fences:
            return {target_files[0]: max(fences, key=len).rstrip() + "\n"}
    return {}


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".fleet-w-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _run_verify(workspace: Path, generated: dict[str, str], verify_cmd: str, timeout: int = 60) -> tuple[bool, str]:
    if not verify_cmd:
        return True, "no verify_cmd"
    # Apply into a temp backup only? Simpler: write files into workspace backup-free? No — use temp copy of target files!
    backups: dict[Path, bytes | None] = {}
    try:
        for rel, content in generated.items():
            dest = workspace / rel
            backups[dest] = dest.read_bytes() if dest.is_file() else None
            _atomic_write_text(dest, content)
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            verify_cmd,
            shell=True,
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            return True, out[-600:] if out else "PASS"
        return False, f"exit {proc.returncode}:\n{out[-1200:]}"
    except subprocess.TimeoutExpired:
        return False, f"Verification timed out after {timeout}s"
    finally:
        # Restore originals; caller commits atomically on pass
        for dest, orig in backups.items():
            if orig is None:
                dest.unlink(missing_ok=True)
            else:
                dest.write_bytes(orig)


class FleetExecutor:
    """Executes tasks across enabled, online Ollama nodes with automatic retry & escalation."""

    def __init__(
        self,
        fleet_client: FleetClient,
        chat_fn: Callable[[dict[str, Any], str, list[dict[str, str]], int], str] | None = None,
    ) -> None:
        self.client = fleet_client
        self._chat_fn = chat_fn
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _call_ollama(self, node: dict[str, Any], model: str, messages: list[dict[str, str]], timeout: int = 180) -> str:
        if self._chat_fn is not None:
            return self._chat_fn(node, model, messages, timeout)
        url = node["ollama_url"].rstrip("/") + "/v1/chat/completions"
        body = json.dumps({
            "model": model,
            "messages": messages,
            "temperature": 0.15,
            "stream": False,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Authorization": "Bearer ollama"},
            method="POST",
        )
        t0 = time.monotonic()
        with self._opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        elapsed = max(0.05, time.monotonic() - t0)
        choices = data.get("choices") or []
        content = str((choices[0].get("message") or {}).get("content", "")) if choices else ""
        usage = data.get("usage") or {}
        comp_toks = int(usage.get("completion_tokens") or 0)
        if comp_toks <= 0 and content:
            comp_toks = max(1, int(len(content) / 4))
        if comp_toks > 0:
            _record_node_tok_s(str(node.get("id") or ""), model, comp_toks, elapsed)
        return content

    def eligible_nodes(self) -> list[dict[str, Any]]:
        nodes = self.client.get_all_nodes()
        return [
            n
            for n in nodes
            if n.get("online")
            and n.get("enabled_by_user")
            and n.get("ollama_status") == "active"
            and (n.get("orchestrator_control_enabled") or not n.get("agent_online"))
            and n.get("installed_models")
        ]

    def _build_candidates(
        self,
        eligible: list[dict[str, Any]],
        preferred_node: str = "",
        preferred_model: str = "",
    ) -> list[tuple[dict[str, Any], str]]:
        """Ordered (node, model) attempts: preferred first, then alternate models/nodes."""
        pairs: list[tuple[dict[str, Any], str]] = []
        seen: set[tuple[str, str]] = set()

        def add(n: dict[str, Any], m: str) -> None:
            key = (n["id"], m)
            if m and m in (n.get("installed_models") or []) and key not in seen:
                seen.add(key)
                pairs.append((n, m))

        if preferred_node:
            for n in eligible:
                if n["id"] == preferred_node or n["name"] == preferred_node:
                    if preferred_model:
                        add(n, preferred_model)
                    for lm in n.get("loaded_models") or []:
                        add(n, lm)
        # Prefer already-loaded models across all eligible nodes first
        for n in eligible:
            for lm in n.get("loaded_models") or []:
                add(n, lm)
        # Then alternate installed models for retry/escalation
        for n in eligible:
            for im in n.get("installed_models") or []:
                add(n, im)
        return pairs

    def execute_task(
        self,
        instruction: str,
        workspace_dir: str,
        target_files: list[str],
        context_files: list[str] | None = None,
        verify_cmd: str = "",
        preferred_node: str = "",
        preferred_model: str = "",
        max_retries: int = 2,
        auto_apply: bool = True,
        task_id: str = "task",
        caller_label: str = "opencode-orchestrator",
    ) -> dict[str, Any]:
        workspace = Path(workspace_dir).resolve()
        if not workspace.is_dir():
            return {"status": "error", "error": f"Workspace not found: {workspace}"}
        try:
            clean_targets = [_validate_rel_path(p, workspace) for p in target_files]
            clean_context = [_validate_rel_path(p, workspace) for p in (context_files or [])]
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        eligible = self.eligible_nodes()
        if not eligible:
            return {
                "status": "escalate_to_master",
                "task_id": task_id,
                "reason": "No online, enabled, unlocked Ollama nodes available.",
            }

        candidates = self._build_candidates(eligible, preferred_node, preferred_model)
        if not candidates:
            return {
                "status": "escalate_to_master",
                "task_id": task_id,
                "reason": "No eligible node/model pairs available.",
            }

        # Build compact context blobs
        blobs: list[str] = []
        for rel in list(dict.fromkeys(clean_context + clean_targets)):
            fp = workspace / rel
            if fp.is_file():
                body = fp.read_text(encoding="utf-8", errors="replace")[:20000]
                blobs.append(f"=== {rel} ===\n{body}")

        history: list[dict[str, Any]] = []
        feedback = ""
        total_attempts = max(1, min(6, max_retries + 1))

        for attempt in range(total_attempts):
            if _ABORT_FLAG_PATH.is_file():
                return {
                    "status": "aborted",
                    "task_id": task_id,
                    "attempts": history,
                    "reason": "Workflow terminated from Orchestrator UI.",
                }
            node, model = candidates[min(attempt, len(candidates) - 1)]
            # Claim node live so its widget shows who is using it
            if node.get("agent_online"):
                self.client.node_action(node["id"], "claim", user=caller_label, task=f"{task_id} ({model})")
            try:
                user_msg = (
                    f"TASK:\n{instruction}\n\n"
                    f"TARGET FILES TO WRITE: {', '.join(clean_targets)}\n\n"
                    "Format EVERY output file strictly as:\n"
                    "===FILE: relative/path===\n<complete content>\n===END_FILE===\n\n"
                    + ("CONTEXT FILES:\n" + "\n\n".join(blobs) if blobs else "")
                )
                if feedback:
                    user_msg += f"\n\nPREVIOUS ATTEMPT FAILED — FIX THESE ISSUES:\n{feedback}"

                messages = [
                    {"role": "system", "content": "You are a precise software engineering worker. Return complete file contents in ===FILE: path=== blocks."},
                    {"role": "user", "content": user_msg},
                ]
                t0 = time.monotonic()
                text = self._call_ollama(node, model, messages)
                elapsed = round(time.monotonic() - t0, 2)
                extracted = extract_files(text, clean_targets)
                generated = {p: extracted[p] for p in clean_targets if p in extracted}
                missing = [p for p in clean_targets if p not in generated]
                if missing:
                    feedback = f"Missing required target file blocks: {', '.join(missing)}"
                    history.append({"attempt": attempt + 1, "node": node["id"], "model": model, "elapsed_s": elapsed, "status": "missing_files", "error": feedback})
                    continue

                ok, verify_out = _run_verify(workspace, generated, verify_cmd)
                if ok:
                    if auto_apply:
                        for rel, content in generated.items():
                            _atomic_write_text(workspace / rel, content)
                    history.append({"attempt": attempt + 1, "node": node["id"], "model": model, "elapsed_s": elapsed, "status": "passed"})
                    return {
                        "status": "passed",
                        "task_id": task_id,
                        "node": node["id"],
                        "model": model,
                        "applied": auto_apply,
                        "files": clean_targets,
                        "verify_output": verify_out,
                        "attempts": history,
                    }

                feedback = verify_out
                history.append({"attempt": attempt + 1, "node": node["id"], "model": model, "elapsed_s": elapsed, "status": "verify_failed", "error": verify_out[:400]})
            except Exception as exc:
                feedback = str(exc)
                history.append({"attempt": attempt + 1, "node": node["id"], "model": model, "status": "error", "error": feedback[:300]})
            finally:
                if node.get("agent_online"):
                    self.client.node_action(node["id"], "release")

        return {
            "status": "escalate_to_master",
            "task_id": task_id,
            "reason": f"All {total_attempts} local retries failed. Master model should take over.",
            "last_error": feedback[:800],
            "attempts": history,
        }
