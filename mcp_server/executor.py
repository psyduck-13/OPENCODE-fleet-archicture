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
import urllib.error
import urllib.request
from typing import Any, Callable

from orchestrator.fleet_client import FleetClient
from orchestrator.state import atomic_write_json, load_json_safe

_NODE_STATS_LOCK = threading.Lock()
_NODE_STATS_PATH = Path.home() / ".config" / "fleet-v2" / "node_stats.json"
_ABORT_FLAG_PATH = Path.home() / ".config" / "fleet-v2" / "abort.flag"
_FAILED_RESP_DIR = Path.home() / ".config" / "fleet-v2" / "failed_responses"
_WS_LOCKS_GUARD = threading.Lock()
_WS_LOCKS: dict[str, threading.Lock] = {}

MAX_CONTEXT_FILE_CHARS = 6000
MAX_TOTAL_CONTEXT_CHARS = 12000
_NON_CODING_MODEL_MARKERS = (
    "blender",
    "llava",
    "bakllava",
    "moondream",
    "embed",
    "nomic-embed",
    "bge-",
    "whisper",
    "tts",
    "stable-diffusion",
)


def _get_workspace_lock(workspace: Path) -> threading.Lock:
    key = str(workspace.resolve())
    with _WS_LOCKS_GUARD:
        lock = _WS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _WS_LOCKS[key] = lock
        return lock


def _is_non_coding_model(model: str) -> bool:
    low = model.lower()
    return any(tok in low for tok in _NON_CODING_MODEL_MARKERS)


def _adaptive_timeout(node_id: str, prompt_chars: int, expected_out_tokens: int = 800, default: int = 120) -> int:
    """Compute a timeout from measured node tok/s in node_stats.json when available."""
    if not node_id:
        return default
    data = load_json_safe(_NODE_STATS_PATH, {})
    st = data.get(node_id) if isinstance(data, dict) else None
    tok_s = float(st.get("tok_s") or 0.0) if isinstance(st, dict) else 0.0
    if tok_s <= 0:
        return default
    prompt_toks = max(1, prompt_chars // 4)
    # Assume prefill is ~4x generation tok/s; add 2x headroom and clamp to [45s, 300s]
    prefill_tps = max(1.0, tok_s * 4.0)
    est_s = (prompt_toks / prefill_tps) + (expected_out_tokens / max(0.5, tok_s))
    return max(45, min(300, int(est_s * 2.0)))


def _log_failed_response(task_id: str, attempt: int, node_id: str, model: str, text: str) -> str:
    try:
        _FAILED_RESP_DIR.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^a-zA-Z0-9_.-]+", "_", task_id or "task")
        fp = _FAILED_RESP_DIR / f"{safe_id}-attempt{attempt}.txt"
        header = f"# task_id={task_id} attempt={attempt} node={node_id} model={model}\n"
        fp.write_text(header + (text or ""), encoding="utf-8", errors="replace")
        return str(fp)
    except Exception:
        return ""


def _build_context_blobs(workspace: Path, target_files: list[str], context_files: list[str]) -> list[str]:
    """Build context blobs under strict per-file and total character budgets."""
    blobs: list[str] = []
    remaining = MAX_TOTAL_CONTEXT_CHARS
    ordered = list(dict.fromkeys(list(target_files) + list(context_files)))
    for rel in ordered:
        if remaining <= 0:
            break
        fp = workspace / rel
        if not fp.is_file():
            continue
        raw = fp.read_text(encoding="utf-8", errors="replace")
        cap = min(MAX_CONTEXT_FILE_CHARS, remaining)
        if len(raw) > cap:
            note = f"\n... [TRUNCATED {len(raw) - cap} chars to fit {MAX_TOTAL_CONTEXT_CHARS}-char budget]"
            body = raw[:max(0, cap - len(note))] + note
        else:
            body = raw
        blobs.append(f"=== {rel} ===\n{body}")
        remaining -= len(body)
    return blobs


def _is_unrecoverable_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 404, 422):
        return True
    msg = str(exc).lower()
    if "connection refused" in msg or "http error 400" in msg or "http error 404" in msg:
        return True
    return False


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


def _normalize_extracted_path(raw: str) -> str:
    rel = raw.strip().strip("`\"'").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def extract_files(text: str, target_files: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    pat = re.compile(
        r"^[ \t]*`?===\s*FILE:\s*([^\n=]+?)\s*===`?[ \t]*\n(.*?)^[ \t]*`?===\s*END_FILE\s*===`?[ \t]*$",
        re.DOTALL | re.MULTILINE,
    )
    for m in pat.finditer(text):
        rel = _normalize_extracted_path(m.group(1))
        body = m.group(2)
        fenced = re.fullmatch(r"\s*```[a-zA-Z0-9_+-]*\n(.*?)\n```\s*", body, re.DOTALL)
        if fenced:
            body = fenced.group(1)
        found[rel] = body.rstrip() + "\n"
    open_pat = re.compile(r"^[ \t]*`?===\s*FILE:\s*([^\n=]+?)\s*===`?[ \t]*\n", re.MULTILINE)
    open_matches = list(open_pat.finditer(text))
    if found and len(found) >= len(open_matches):
        return found

    # Handle an unclosed final ===FILE: ...=== block (e.g., slight output truncation)
    if open_matches:
        for idx, m in enumerate(open_matches):
            rel = _normalize_extracted_path(m.group(1))
            if rel in found:
                continue
            start = m.end()
            end = open_matches[idx + 1].start() if idx + 1 < len(open_matches) else len(text)
            body = re.sub(r"^[ \t]*`?===\s*END_FILE\s*===`?[ \t]*$", "", text[start:end], flags=re.MULTILINE)
            fenced = re.fullmatch(r"\s*```[a-zA-Z0-9_+-]*\n(.*?)\n```\s*", body, re.DOTALL)
            if fenced:
                body = fenced.group(1)
            found[rel] = body.rstrip() + "\n"
        if found:
            return found

    # Fallback: match heading/bold filename labels immediately followed by a fenced code block
    md_pat = re.compile(
        r"(?:^|\n)[ \t]*(?:#{1,4}\s*(?:File:\s*)?|\*\*(?:File:\s*)?|`?)([A-Za-z0-9_./-]+\.[A-Za-z0-9_-]+)(?:`?|\*\*)[ \t]*:?\s*\n+```[a-zA-Z0-9_+-]*\n(.*?)\n```",
        re.DOTALL,
    )
    target_norm = {_normalize_extracted_path(t): t for t in target_files}
    for m in md_pat.finditer(text):
        rel = _normalize_extracted_path(m.group(1))
        if rel in target_norm:
            found[target_norm[rel]] = m.group(2).rstrip() + "\n"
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
        strict_node: bool = False,
    ) -> list[tuple[dict[str, Any], str]]:
        """Ordered (node, model) attempts: preferred first, then alternate coding models/nodes."""
        pairs: list[tuple[dict[str, Any], str]] = []
        seen: set[tuple[str, str]] = set()

        def add(n: dict[str, Any], m: str, allow_non_coding: bool = False) -> None:
            key = (n["id"], m)
            if not m or m not in (n.get("installed_models") or []) or key in seen:
                return
            if not allow_non_coding and _is_non_coding_model(m):
                return
            seen.add(key)
            pairs.append((n, m))

        pool = eligible
        if strict_node and preferred_node:
            pool = [n for n in eligible if n["id"] == preferred_node or n["name"] == preferred_node]

        if preferred_node:
            for n in pool:
                if n["id"] == preferred_node or n["name"] == preferred_node:
                    if preferred_model:
                        add(n, preferred_model, allow_non_coding=True)
                    for lm in n.get("loaded_models") or []:
                        add(n, lm)
        # Prefer already-loaded coding models across candidate pool first
        for n in pool:
            for lm in n.get("loaded_models") or []:
                add(n, lm)
        # Then alternate installed coding models for retry/escalation
        for n in pool:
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
        strict_node: bool = False,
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
                "node": preferred_node,
                "model": preferred_model,
                "reason": "No online, enabled, unlocked Ollama nodes available.",
            }

        candidates = self._build_candidates(
            eligible,
            preferred_node,
            preferred_model,
            strict_node=strict_node,
        )
        if not candidates:
            return {
                "status": "escalate_to_master",
                "task_id": task_id,
                "node": preferred_node,
                "model": preferred_model,
                "reason": "No eligible node/model pairs available.",
            }

        blobs = _build_context_blobs(workspace, clean_targets, clean_context)
        ws_lock = _get_workspace_lock(workspace)

        history: list[dict[str, Any]] = []
        feedback = ""
        last_node_id = candidates[0][0]["id"]
        last_model = candidates[0][1]
        total_attempts = max(1, min(6, max_retries + 1))

        system_prompt = (
            "You are a precise software engineering worker. "
            "Output ONLY complete file contents using this exact delimiter format:\n"
            "===FILE: src/example.js===\n"
            "export const ok = true;\n"
            "===END_FILE===\n"
            "Do not omit ===FILE: ...=== or ===END_FILE===. Do not wrap markers in commentary."
        )

        for attempt in range(total_attempts):
            if _ABORT_FLAG_PATH.is_file():
                return {
                    "status": "aborted",
                    "task_id": task_id,
                    "node": last_node_id,
                    "model": last_model,
                    "attempts": history,
                    "reason": "Workflow terminated from Orchestrator UI.",
                }
            if strict_node and attempt >= len(candidates):
                break
            node, model = candidates[min(attempt, len(candidates) - 1)]
            last_node_id = node["id"]
            last_model = model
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
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_msg},
                ]
                call_timeout = _adaptive_timeout(node["id"], len(user_msg) + len(system_prompt))
                t0 = time.monotonic()
                text = self._call_ollama(node, model, messages, timeout=call_timeout)
                elapsed = round(time.monotonic() - t0, 2)
                extracted = extract_files(text, clean_targets)
                generated = {p: extracted[p] for p in clean_targets if p in extracted}
                missing = [p for p in clean_targets if p not in generated]
                if missing:
                    log_path = _log_failed_response(task_id, attempt + 1, node["id"], model, text)
                    suffix = f" (raw logged: {log_path})" if log_path else ""
                    feedback = f"Missing required target file blocks: {', '.join(missing)}{suffix}"
                    history.append({
                        "attempt": attempt + 1,
                        "node": node["id"],
                        "model": model,
                        "elapsed_s": elapsed,
                        "status": "missing_files",
                        "error": feedback,
                        "raw_log": log_path,
                    })
                    continue

                with ws_lock:
                    ok, verify_out = _run_verify(workspace, generated, verify_cmd)
                    if ok and auto_apply:
                        for rel, content in generated.items():
                            _atomic_write_text(workspace / rel, content)
                if ok:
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
                unrecoverable = _is_unrecoverable_error(exc)
                history.append({
                    "attempt": attempt + 1,
                    "node": node["id"],
                    "model": model,
                    "status": "error",
                    "error": feedback[:300],
                    "fail_fast": unrecoverable,
                })
                if unrecoverable and attempt + 1 >= len(candidates):
                    break
            finally:
                if node.get("agent_online"):
                    self.client.node_action(node["id"], "release")

        return {
            "status": "escalate_to_master",
            "task_id": task_id,
            "node": last_node_id,
            "model": last_model,
            "reason": f"All {len(history) or total_attempts} local attempts failed. Master model should take over.",
            "last_error": feedback[:800],
            "attempts": history,
        }
