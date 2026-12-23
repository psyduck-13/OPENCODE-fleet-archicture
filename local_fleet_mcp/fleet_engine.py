"""Parallel ZeroTier local-LLM execution engine with governed verify-retry loop,
best-of-N racing, codebase scouting, and safe staged diff/apply."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import difflib
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Optional

from .fleet_config import (
    DEFAULT_CONFIG,
    DEFAULT_PROFILE,
    LocalWorker,
    NoRedirect,
    PROJECT_ROOT,
    ROUTING_CONFIG,
    emit_fleet_event,
    load_capability_stats,
    load_enabled_slots,
    load_workers,
    probe_fleet,
    score_worker_for_task,
)

RESERVED_NAMES = {".git", ".opencode", "opencode.json", "opencode.jsonc", ".env"}
COPY_IGNORE = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
    ".venv",
    ".venv-control-center",
    "venv",
    ".control-center",
    ".local-fleet-staging",
    "orchestrator-v4-runs",
    "capability-v3-runs",
    "hybrid-five-stage-runs",
    "V42_final_checkpoint",
}
STAGING_ROOT = PROJECT_ROOT / ".local-fleet-staging"


def _validate_rel_path(rel_path: str, workspace: Optional[Path] = None) -> str:
    """Validate that rel_path is a safe path inside workspace without traversal or reserved segments.

    If an absolute path is provided and lies strictly inside `workspace`, normalize it to a
    relative path automatically.
    """
    norm = str(rel_path).strip().replace("\\", "/")
    if not norm or "\0" in norm:
        raise ValueError(f"Unsafe path: {rel_path!r}")
    if norm.startswith("/"):
        if workspace is None:
            raise ValueError(f"Unsafe path: {rel_path!r}")
        ws_resolved = workspace.resolve()
        candidate = Path(norm).resolve()
        if not candidate.is_relative_to(ws_resolved):
            raise ValueError(f"Path outside workspace ({ws_resolved}): {rel_path!r}")
        norm = candidate.relative_to(ws_resolved).as_posix()
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in ("..", ".") or p.lower() in RESERVED_NAMES for p in parts):
        raise ValueError(f"Reserved or traversal path: {rel_path!r}")
    return "/".join(parts)


READ_ONLY_TASK_TYPES = {"scout", "explore", "review", "analysis", "parse", "audit"}


def _normalize_task_dict(t: dict[str, Any]) -> dict[str, Any]:
    """Normalize common LLM parameter aliases (prompt/description -> instruction, etc.)."""
    out = dict(t)
    ttype = str(out.get("task_type") or "").strip().lower()
    if not out.get("instruction"):
        for alias in ("prompt", "description", "task", "objective", "query"):
            if out.get(alias):
                out["instruction"] = str(out[alias])
                break
    if not out.get("context_files"):
        ctx_aliases = ("input_files", "read_files", "source_files", "files") if ttype in READ_ONLY_TASK_TYPES else ("input_files", "read_files", "source_files")
        for alias in ctx_aliases:
            val = out.get(alias)
            if val:
                out["context_files"] = [val] if isinstance(val, str) else list(val)
                break
    elif isinstance(out["context_files"], str):
        out["context_files"] = [out["context_files"]]
    if not out.get("target_files"):
        tgt_aliases = ("output_files", "target_file", "output_file") if ttype in READ_ONLY_TASK_TYPES else ("output_files", "target_file", "output_file", "files")
        for alias in tgt_aliases:
            val = out.get(alias)
            if val:
                out["target_files"] = [val] if isinstance(val, str) else list(val)
                break
    elif isinstance(out["target_files"], str):
        out["target_files"] = [out["target_files"]]
    return out


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".fleet-tmp-")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def extract_files_from_response(text: str, target_files: list[str]) -> dict[str, str]:
    """Parse ===FILE: path=== ... ===END_FILE=== blocks, with single-file fenced fallback."""
    found: dict[str, str] = {}
    pattern = re.compile(
        r"===\s*FILE:\s*([^\n=]+?)\s*===\s*\n(.*?)===\s*END_FILE\s*===",
        re.DOTALL,
    )
    for match in pattern.finditer(text):
        raw_path = match.group(1).strip().strip("`\"'")
        try:
            rel = _validate_rel_path(raw_path)
        except ValueError:
            continue
        body = match.group(2)
        # Strip accidental outer markdown fences inside FILE block
        fenced = re.fullmatch(r"\s*```[a-zA-Z0-9_+-]*\n(.*?)\n```\s*", body, re.DOTALL)
        if fenced:
            body = fenced.group(1)
        found[rel] = body.rstrip() + "\n"

    if found:
        return found

    # Fallback for single-target-file responses wrapped in a markdown code block
    if len(target_files) == 1:
        fences = re.findall(r"```[a-zA-Z0-9_+-]*\n(.*?)\n```", text, re.DOTALL)
        if fences:
            # Pick the largest code block (usually the complete file)
            best = max(fences, key=len)
            return {target_files[0]: best.rstrip() + "\n"}
    return {}


def _build_unified_diff(workspace: Path, generated: dict[str, str], max_chars: int = 3500) -> str:
    chunks: list[str] = []
    for rel, new_text in sorted(generated.items()):
        old_path = workspace / rel
        old_lines = old_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if old_path.is_file() else []
        new_lines = new_text.splitlines(keepends=True)
        diff = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                n=2,
            )
        )
        if diff:
            chunks.append("".join(diff))
    combined = "\n".join(chunks)
    if len(combined) > max_chars:
        return combined[:max_chars] + f"\n... [diff truncated, {len(combined) - max_chars} chars omitted]"
    return combined or "(no textual diff)"


def _copy_workspace_for_verify(src: Path, dst: Path) -> None:
    """Copy lightweight project files for isolated verification."""
    def ignore_fn(directory: str, names: list[str]) -> set[str]:
        ignored = set()
        for name in names:
            if name in COPY_IGNORE or name.endswith((".tar.gz", ".pyc", ".db", ".sqlite3")):
                ignored.add(name)
        return ignored

    shutil.copytree(src, dst, ignore=ignore_fn, dirs_exist_ok=True, symlinks=False)


class LocalFleetEngine:
    """Thread-safe parallel dispatcher across the 4 ZeroTier VPN local LLM slots."""

    def __init__(
        self,
        config_path: Path = DEFAULT_CONFIG,
        profile_path: Path = DEFAULT_PROFILE,
        staging_root: Path = STAGING_ROOT,
        routing_path: Path = ROUTING_CONFIG,
        chat_fn: Optional[Callable[[LocalWorker, list[dict[str, str]], int, int], dict[str, Any]]] = None,
    ):
        self.config_path = Path(config_path)
        self.profile_path = Path(profile_path)
        self.staging_root = Path(staging_root)
        self.routing_path = Path(routing_path)
        self._chat_fn = chat_fn
        self._slot_locks: dict[str, threading.Lock] = {
            slot: threading.Lock() for slot in ("asus", "i7", "gpu2", "i9")
        }
        self._busy_slots: set[str] = set()
        self._busy_guard = threading.Lock()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def _get_slot_lock(self, slot: str) -> threading.Lock:
        with self._busy_guard:
            if slot not in self._slot_locks:
                self._slot_locks[slot] = threading.Lock()
            return self._slot_locks[slot]

    def _call_local_llm(
        self,
        worker: LocalWorker,
        messages: list[dict[str, str]],
        max_tokens: int = 3072,
        timeout: int = 180,
    ) -> dict[str, Any]:
        """Call one local OpenAI-compatible endpoint with streaming telemetry."""
        if self._chat_fn is not None:
            return self._chat_fn(worker, messages, max_tokens, timeout)

        req_id = uuid.uuid4().hex
        body = {
            "model": worker.model,
            "messages": messages,
            "temperature": 0.15,
            "max_tokens": min(max_tokens, worker.output_limit),
            "stream": True,
        }
        headers = {"Content-Type": "application/json"}
        if worker.api_key:
            headers["Authorization"] = f"Bearer {worker.api_key}"

        req = urllib.request.Request(
            worker.base_url + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        started = time.monotonic()
        first_token_at: Optional[float] = None
        content_parts: list[str] = []
        completion_tokens = 0
        http_status: Optional[int] = None

        emit_fleet_event("request_start", slot=worker.slot, model=worker.ref, request=req_id)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                http_status = resp.status
                ctype = resp.headers.get("Content-Type", "")
                if "text/event-stream" in ctype:
                    for raw_line in resp:
                        line = raw_line.strip()
                        if not line.startswith(b"data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == b"[DONE]":
                            break
                        try:
                            frame = json.loads(payload)
                        except ValueError:
                            continue
                        usage = frame.get("usage") or {}
                        if isinstance(usage.get("completion_tokens"), int):
                            completion_tokens = usage["completion_tokens"]
                        for choice in frame.get("choices", []):
                            delta = choice.get("delta") or {}
                            chunk = delta.get("content")
                            if isinstance(chunk, str) and chunk:
                                if first_token_at is None:
                                    first_token_at = time.monotonic()
                                    emit_fleet_event("first_output", slot=worker.slot, model=worker.ref, request=req_id)
                                content_parts.append(chunk)
                                emit_fleet_event("output", slot=worker.slot, model=worker.ref, request=req_id, bytes=len(chunk.encode()))
                            else:
                                reasoning = delta.get("reasoning") or delta.get("reasoning_content")
                                if isinstance(reasoning, str) and reasoning:
                                    if first_token_at is None:
                                        first_token_at = time.monotonic()
                                        emit_fleet_event("first_output", slot=worker.slot, model=worker.ref, request=req_id)
                                    emit_fleet_event("output", slot=worker.slot, model=worker.ref, request=req_id, bytes=len(reasoning.encode()), reasoning_bytes=len(reasoning.encode()))
                else:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    choices = data.get("choices") or []
                    if choices:
                        msg = choices[0].get("message") or {}
                        text = msg.get("content") or ""
                        if text:
                            first_token_at = time.monotonic()
                            content_parts.append(text)
                    usage = data.get("usage") or {}
                    if isinstance(usage.get("completion_tokens"), int):
                        completion_tokens = usage["completion_tokens"]
        except urllib.error.HTTPError as exc:
            http_status = exc.code
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()[:280]
            except Exception:
                pass
            detail = f" — {err_body}" if err_body else ""
            raise RuntimeError(f"Worker {worker.key} ({worker.slot}) HTTP {exc.code}{detail}") from None
        except Exception as exc:
            raise RuntimeError(f"Worker {worker.key} ({worker.slot}) error: {type(exc).__name__}") from None
        finally:
            emit_fleet_event(
                "request_end",
                slot=worker.slot,
                model=worker.ref,
                request=req_id,
                http=http_status,
                complete=bool(content_parts),
            )

        elapsed = max(0.001, time.monotonic() - started)
        text = "".join(content_parts)
        if not completion_tokens:
            completion_tokens = max(1, len(text) // 4)
        gen_time = max(0.05, time.monotonic() - (first_token_at or started))
        return {
            "text": text,
            "elapsed_s": round(elapsed, 2),
            "ttft_s": round((first_token_at - started), 2) if first_token_at else None,
            "tokens": completion_tokens,
            "tok_s": round(completion_tokens / gen_time, 1),
        }

    def _ready_workers(self) -> tuple[dict[str, LocalWorker], dict[str, dict[str, Any]]]:
        workers = load_workers(self.config_path)
        health = probe_fleet(workers)
        enabled_slots = load_enabled_slots(self.routing_path)
        for slot, h in health.items():
            h["enabled"] = bool(enabled_slots.get(slot, True))
        ready = {
            k: w
            for k, w in workers.items()
            if enabled_slots.get(w.slot, True)
            and health.get(w.slot, {}).get("ready")
            and w.model in health.get(w.slot, {}).get("models_available", [])
        }
        return ready, health

    def fleet_status(self) -> dict[str, Any]:
        """Return live ZeroTier VPN status of all 4 local laptops and 6 worker profiles."""
        workers = load_workers(self.config_path)
        health = probe_fleet(workers)
        enabled_slots = load_enabled_slots(self.routing_path)
        for slot, h in health.items():
            h["enabled"] = bool(enabled_slots.get(slot, True))
        stats = load_capability_stats(self.profile_path)
        ready_workers = [
            {
                "worker": w.key,
                "model": w.model,
                "slot": w.slot,
                "endpoint": w.host_port,
                "roles": list(w.roles),
                "est_tok_s": w.est_tok_s,
            }
            for w in workers.values()
            if enabled_slots.get(w.slot, True)
            and health.get(w.slot, {}).get("ready")
            and w.model in health.get(w.slot, {}).get("models_available", [])
        ]
        online_slots = sum(1 for s, h in health.items() if h.get("ready") and enabled_slots.get(s, True))
        disabled_slots = sorted(s for s, on in enabled_slots.items() if not on)
        return {
            "online_slots": online_slots,
            "total_slots": len(health),
            "parallel_capacity": online_slots,
            "disabled_slots": disabled_slots,
            "slots": health,
            "ready_workers": ready_workers,
            "profile_entries": len(stats),
        }

    def _pick_worker(
        self,
        ready: dict[str, LocalWorker],
        task_type: str,
        stats: dict[str, dict[str, float]],
        preferred_worker: Optional[str] = None,
        exclude: set[str] | None = None,
    ) -> Optional[LocalWorker]:
        exclude = exclude or set()
        if preferred_worker and preferred_worker in ready and preferred_worker not in exclude:
            return ready[preferred_worker]
        candidates = [w for k, w in ready.items() if k not in exclude]
        if not candidates:
            return None
        with self._busy_guard:
            busy = set(self._busy_slots)
        return min(candidates, key=lambda w: score_worker_for_task(w, task_type, stats, busy))

    def _build_task_messages(
        self,
        instruction: str,
        target_files: list[str],
        context_blobs: dict[str, str],
        feedback: Optional[str] = None,
        worker: Optional[LocalWorker] = None,
    ) -> list[dict[str, str]]:
        sys_msg = (
            "You are a focused local software engineer worker governed by a cloud architect. "
            "Produce clean, complete, production-ready file contents for ONLY the requested target files. "
            "Format EVERY output file strictly as:\n"
            "===FILE: relative/path.py===\n"
            "<complete file contents>\n"
            "===END_FILE===\n"
            "Do not omit code with placeholders or ellipses. Do not wrap file blocks in Markdown fences."
        )
        # Strictly fit total prompt within worker's context_limit (prevents Colibri HTTP 400!)
        ctx_tokens = worker.context_limit if worker else 16384
        out_tokens = min(3072, worker.output_limit if worker else 3072)
        # Conservative ~2.8 chars/token for code so C/C++/Python never overflows 16K context
        total_char_budget = max(6000, int((ctx_tokens - out_tokens - 600) * 2.8))
        header_text = f"TASK:\n{instruction}\n\nTARGET FILES TO WRITE: {', '.join(target_files)}"
        feedback_text = (
            f"\nPREVIOUS ATTEMPT FAILED VERIFICATION. Fix the root cause cleanly:\n{feedback}"
            if feedback
            else ""
        )
        remaining = max(2000, total_char_budget - len(sys_msg) - len(header_text) - len(feedback_text))

        parts = [header_text]
        if context_blobs:
            parts.append("\nEXISTING / CONTEXT FILES:")
            n_files = len(context_blobs)
            per_file_cap = max(800, remaining // max(1, n_files))
            used = 0
            for rel, body in context_blobs.items():
                avail = remaining - used
                if avail <= 200:
                    parts.append(f"\n--- {rel} ---\n[omitted: context budget reached; split into smaller batches]")
                    continue
                cap = min(per_file_cap, avail)
                snippet = body if len(body) <= cap else (body[:cap] + f"\n... [truncated {len(body) - cap} chars to fit {ctx_tokens}-token local context]")
                parts.append(f"\n--- {rel} ---\n{snippet}")
                used += len(snippet) + len(rel) + 20
        if feedback_text:
            parts.append(feedback_text)
        return [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": "\n".join(parts)},
        ]

    def _run_verification(
        self,
        workspace: Path,
        generated: dict[str, str],
        verify_cmd: str,
        timeout: int = 60,
    ) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory(prefix="fleet-verify-") as td:
            sandbox = Path(td) / "repo"
            _copy_workspace_for_verify(workspace, sandbox)
            for rel, content in generated.items():
                dest = sandbox / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")
            try:
                proc = subprocess.run(
                    verify_cmd,
                    shell=True,
                    cwd=sandbox,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                if proc.returncode == 0:
                    return True, combined[-600:] if combined else "PASS"
                return False, f"exit {proc.returncode}:\n{combined[-1500:]}"
            except subprocess.TimeoutExpired:
                return False, f"Verification timed out after {timeout}s"

    def _stage_candidate(
        self,
        run_id: str,
        task_id: str,
        generated: dict[str, str],
        meta: dict[str, Any],
    ) -> Path:
        dest = self.staging_root / run_id / task_id
        dest.mkdir(parents=True, exist_ok=True)
        manifest = {"run_id": run_id, "task_id": task_id, "files": {}, **meta}
        for rel, content in generated.items():
            raw = content.encode("utf-8")
            out_file = dest / "files" / rel
            _atomic_write(out_file, raw)
            manifest["files"][rel] = hashlib.sha256(raw).hexdigest()
        _atomic_write(dest / "meta.json", json.dumps(manifest, indent=2).encode("utf-8"))
        return dest

    def run_task(
        self,
        instruction: str,
        workspace_dir: str,
        target_files: list[str],
        context_files: Optional[list[str]] = None,
        task_type: str = "implementation",
        verify_cmd: Optional[str] = None,
        preferred_worker: Optional[str] = None,
        max_local_retries: int = 2,
        auto_apply: bool = False,
        timeout_seconds: int = 180,
        task_id: Optional[str] = None,
        run_id: Optional[str] = None,
        _ready_cache: Optional[dict[str, LocalWorker]] = None,
    ) -> dict[str, Any]:
        """Run a single coding task on an optimal local LLM with automated local verify-retry loop."""
        workspace = Path(workspace_dir).resolve()
        if not workspace.is_dir():
            return {"status": "error", "error": f"Workspace directory not found: {workspace}"}
        if not target_files:
            return {"status": "error", "error": "target_files must contain at least one relative file path"}

        try:
            clean_targets = [_validate_rel_path(p, workspace) for p in target_files]
            clean_context = [_validate_rel_path(p, workspace) for p in (context_files or [])]
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        # Include existing target files in context automatically so edits preserve structure
        context_blobs: dict[str, str] = {}
        for rel in list(dict.fromkeys(clean_context + clean_targets)):
            fp = workspace / rel
            if fp.is_file():
                text = fp.read_text(encoding="utf-8", errors="replace")
                if len(text) > 24000:
                    text = text[:24000] + "\n# ... [truncated]"
                context_blobs[rel] = text

        if _ready_cache is not None:
            ready = _ready_cache
        else:
            ready, _ = self._ready_workers()
        if not ready:
            return {
                "status": "no_workers",
                "error": "No local LLM endpoints are currently online/ready. Start them in `llm-status` or via `fleet_control_node`.",
            }

        stats = load_capability_stats(self.profile_path)
        run_id = run_id or uuid.uuid4().hex[:10]
        task_id = task_id or f"task-{uuid.uuid4().hex[:6]}"
        tried: set[str] = set()
        attempts_log: list[dict[str, Any]] = []
        feedback: Optional[str] = None
        last_generated: dict[str, str] = {}
        last_verify_out = ""

        for attempt_num in range(1, max(1, min(4, max_local_retries + 1)) + 1):
            worker = self._pick_worker(
                ready,
                task_type,
                stats,
                preferred_worker=preferred_worker if attempt_num == 1 else None,
                exclude=tried,
            )
            if worker is None:
                # If all distinct workers tried, allow retrying best available once
                worker = self._pick_worker(ready, task_type, stats)
            if worker is None:
                break
            tried.add(worker.key)

            messages = self._build_task_messages(instruction, clean_targets, context_blobs, feedback, worker=worker)
            slot_lock = self._get_slot_lock(worker.slot)
            with slot_lock:
                with self._busy_guard:
                    self._busy_slots.add(worker.slot)
                try:
                    call_res = self._call_local_llm(worker, messages, timeout=timeout_seconds)
                except Exception as exc:
                    attempts_log.append({
                        "attempt": attempt_num,
                        "worker": worker.key,
                        "slot": worker.slot,
                        "status": "llm_error",
                        "error": str(exc),
                    })
                    feedback = f"Previous worker ({worker.key}) errored: {exc}"
                    continue
                finally:
                    with self._busy_guard:
                        self._busy_slots.discard(worker.slot)

            extracted = extract_files_from_response(call_res["text"], clean_targets)
            # Restrict strictly to declared target_files
            generated = {p: extracted[p] for p in clean_targets if p in extracted}
            missing = [p for p in clean_targets if p not in generated]
            if missing:
                attempts_log.append({
                    "attempt": attempt_num,
                    "worker": worker.key,
                    "slot": worker.slot,
                    "elapsed_s": call_res["elapsed_s"],
                    "tok_s": call_res["tok_s"],
                    "status": "incomplete_output",
                    "missing_files": missing,
                })
                feedback = (
                    f"Missing required ===FILE: ...=== blocks for: {', '.join(missing)}. "
                    "You MUST output complete file contents wrapped in ===FILE: path=== and ===END_FILE===."
                )
                continue

            last_generated = generated
            verified = True
            verify_out = "not_requested"
            if verify_cmd:
                verified, verify_out = self._run_verification(workspace, generated, verify_cmd)
                last_verify_out = verify_out

            attempts_log.append({
                "attempt": attempt_num,
                "worker": worker.key,
                "slot": worker.slot,
                "model": worker.model,
                "elapsed_s": call_res["elapsed_s"],
                "tok_s": call_res["tok_s"],
                "tokens": call_res["tokens"],
                "status": "passed" if verified else "verify_failed",
            })

            if verified:
                diff = _build_unified_diff(workspace, generated)
                self._stage_candidate(run_id, task_id, generated, {"worker": worker.key, "verified": bool(verify_cmd)})
                applied_files: list[str] = []
                if auto_apply:
                    for rel, content in generated.items():
                        _atomic_write(workspace / rel, content.encode("utf-8"))
                        applied_files.append(rel)
                return {
                    "status": "passed",
                    "run_id": run_id,
                    "task_id": task_id,
                    "worker": worker.key,
                    "slot": worker.slot,
                    "model": worker.model,
                    "applied": auto_apply,
                    "applied_files": applied_files,
                    "files": sorted(generated.keys()),
                    "verified": bool(verify_cmd),
                    "verify_output": verify_out,
                    "diff": diff,
                    "attempts": attempts_log,
                }
            feedback = verify_out

        # All local retries exhausted: stage last candidate for cloud inspection
        diff = _build_unified_diff(workspace, last_generated) if last_generated else ""
        if last_generated:
            self._stage_candidate(run_id, task_id, last_generated, {"verified": False})
        return {
            "status": "failed",
            "run_id": run_id,
            "task_id": task_id,
            "applied": False,
            "verify_output": last_verify_out or (feedback or "Local workers failed to produce valid output"),
            "diff": diff,
            "attempts": attempts_log,
        }

    def dispatch_parallel(
        self,
        tasks: list[dict[str, Any]],
        workspace_dir: str,
        auto_apply: bool = False,
        max_local_retries: int = 2,
    ) -> dict[str, Any]:
        """Execute N independent coding tasks using a dynamic work-stealing queue:
        one dedicated worker thread per online physical laptop (i7, gpu2, i9, asus)
        continuously pulls the next task the instant it finishes — keeping all 3 Lenovos
        and ASUS 100% active with zero wave-barrier idle time."""
        if not tasks:
            return {"status": "error", "error": "tasks list is empty"}

        # Normalize aliases and enforce disjoint target_files across parallel tasks
        norm_raw = [_normalize_task_dict(t) for t in tasks]
        workspace = Path(workspace_dir).resolve()

        owners: dict[str, str] = {}
        conflicts: list[str] = []
        normalized_tasks: list[tuple[str, dict[str, Any]]] = []
        for idx, t in enumerate(norm_raw):
            tid = str(t.get("task_id") or f"t{idx + 1}")
            ttype = str(t.get("task_type") or "").strip().lower()
            if not t.get("instruction"):
                return {"status": "error", "error": f"Task {tid} is missing 'instruction' (or 'prompt'/'description')"}
            if t.get("context_files"):
                try:
                    t["context_files"] = [_validate_rel_path(fp, workspace) for fp in t["context_files"]]
                except ValueError as exc:
                    return {"status": "error", "error": str(exc)}
            has_targets = bool(t.get("target_files"))
            has_context = bool(t.get("context_files"))
            # Support read-only parallel analysis/parsing tasks (no target_files required)
            if not has_targets and has_context:
                t["_read_only"] = True
                t["target_files"] = []
                if not ttype:
                    t["task_type"] = "scout"
                normalized_tasks.append((tid, t))
                continue
            if not has_targets:
                return {
                    "status": "error",
                    "error": f"Task {tid} is missing 'target_files' (output files to write) or 'context_files' (read-only files to analyze)",
                }
            clean_t_files = []
            for fp in t.get("target_files") or []:
                try:
                    rel = _validate_rel_path(fp, workspace)
                except ValueError as exc:
                    return {"status": "error", "error": str(exc)}
                if rel in owners:
                    conflicts.append(f"{rel} (owned by both {owners[rel]} and {tid})")
                else:
                    owners[rel] = tid
                clean_t_files.append(rel)
            t["target_files"] = clean_t_files
            normalized_tasks.append((tid, t))
        if conflicts:
            return {
                "status": "error",
                "error": (
                    "Conflicting target_files in parallel batch: "
                    + "; ".join(conflicts)
                    + ". Put read-only files to analyze in 'context_files' (NOT 'target_files'); "
                    "for read-only parsing/analysis omit 'target_files' and set task_type='scout', "
                    "or give each writing task a unique output file in 'target_files' (e.g. 'docs/part1.md')."
                ),
            }
        workspace_dir = str(workspace)

        ready, health = self._ready_workers()
        if not ready:
            return {
                "status": "no_workers",
                "error": "No local LLM endpoints are currently online/ready.",
                "slots": health,
            }

        run_id = uuid.uuid4().hex[:10]
        started = time.monotonic()
        stats = load_capability_stats(self.profile_path)

        # Group ready workers by physical slot; on ASUS prefer already-resident VRAM model to avoid swap delays
        slot_workers: dict[str, list[LocalWorker]] = {}
        for w in ready.values():
            slot_workers.setdefault(w.slot, []).append(w)
        resident_by_slot = {
            slot: set(h.get("resident_models") or [])
            for slot, h in health.items()
        }

        def pick_worker_for_slot(slot: str, task_type: str, preferred: Optional[str]) -> LocalWorker:
            ws = slot_workers[slot]
            if preferred:
                for w in ws:
                    if w.key == preferred:
                        return w
            # Prefer already-resident model on multi-model slots (ASUS) to avoid reload stalls
            res_models = resident_by_slot.get(slot, set())
            resident_ws = [w for w in ws if w.model in res_models]
            pool_ws = resident_ws or ws
            return min(pool_ws, key=lambda w: score_worker_for_task(w, task_type, stats, set()))

        work_q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        for item in normalized_tasks:
            work_q.put(item)

        results: dict[str, dict[str, Any]] = {}
        results_lock = threading.Lock()
        tasks_per_slot: dict[str, int] = {slot: 0 for slot in slot_workers}

        def slot_runner(slot: str) -> None:
            while True:
                try:
                    tid, t = work_q.get_nowait()
                except queue.Empty:
                    return
                try:
                    ttype = str(t.get("task_type") or "implementation")
                    w = pick_worker_for_slot(slot, ttype, t.get("preferred_worker"))
                    if t.get("_read_only"):
                        res = self.local_scout(
                            query=str(t["instruction"]),
                            files=list(t.get("context_files") or []),
                            workspace_dir=workspace_dir,
                            preferred_worker=w.key,
                            _ready_cache=ready,
                        )
                        res["task_id"] = tid
                        if res.get("status") == "ok":
                            res["status"] = "passed"
                    else:
                        res = self.run_task(
                            instruction=str(t["instruction"]),
                            workspace_dir=workspace_dir,
                            target_files=list(t["target_files"]),
                            context_files=t.get("context_files"),
                            task_type=ttype,
                            verify_cmd=t.get("verify_cmd"),
                            preferred_worker=w.key,
                            max_local_retries=int(t.get("max_local_retries", max_local_retries)),
                            auto_apply=bool(t.get("auto_apply", auto_apply)),
                            timeout_seconds=int(t.get("timeout_seconds", 180)),
                            task_id=tid,
                            run_id=run_id,
                            _ready_cache=ready,
                        )
                    with results_lock:
                        results[tid] = res
                        tasks_per_slot[slot] += 1
                except Exception as exc:
                    with results_lock:
                        results[tid] = {"status": "error", "task_id": tid, "slot": slot, "error": str(exc)}
                finally:
                    work_q.task_done()

        # Prioritize spawning all 3 Lenovo slots + ASUS simultaneously
        ordered_slots = [s for s in ("i7", "gpu2", "i9", "asus") if s in slot_workers]
        for s in slot_workers:
            if s not in ordered_slots:
                ordered_slots.append(s)

        threads = [
            threading.Thread(target=slot_runner, args=(slot,), name=f"fleet-slot-{slot}", daemon=True)
            for slot in ordered_slots
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        passed = sum(1 for r in results.values() if r.get("status") == "passed")
        return {
            "status": "all_passed" if passed == len(tasks) else ("partial" if passed > 0 else "all_failed"),
            "run_id": run_id,
            "passed": passed,
            "total": len(tasks),
            "wall_seconds": round(time.monotonic() - started, 2),
            "parallel_slots_used": sorted({r.get("slot") for r in results.values() if r.get("slot")}),
            "tasks_per_slot": tasks_per_slot,
            "results": [results[tid] for tid, _ in normalized_tasks],
        }

    def race_solve(
        self,
        instruction: str,
        workspace_dir: str,
        target_files: list[str],
        verify_cmd: str,
        context_files: Optional[list[str]] = None,
        task_type: str = "debug",
        auto_apply: bool = True,
        max_racers: int = 3,
    ) -> dict[str, Any]:
        """Best-of-N parallel racing: send one hard problem to multiple laptops simultaneously,
        verify every candidate, and accept/apply the first passing solution."""
        if not verify_cmd:
            return {"status": "error", "error": "fleet_race_solve requires a verify_cmd to pick the winning solution"}

        ready, health = self._ready_workers()
        if not ready:
            return {"status": "no_workers", "error": "No local LLM endpoints ready.", "slots": health}

        stats = load_capability_stats(self.profile_path)
        # Pick 1 best worker per distinct physical slot (up to max_racers)
        by_slot: dict[str, LocalWorker] = {}
        for w in sorted(ready.values(), key=lambda x: score_worker_for_task(x, task_type, stats, set())):
            if w.slot not in by_slot:
                by_slot[w.slot] = w
            if len(by_slot) >= max(1, min(4, max_racers)):
                break

        racers = list(by_slot.values())
        run_id = f"race-{uuid.uuid4().hex[:8]}"
        started = time.monotonic()
        outcomes: list[dict[str, Any]] = []
        winner: Optional[dict[str, Any]] = None

        with ThreadPoolExecutor(max_workers=len(racers)) as pool:
            futs = {
                pool.submit(
                    self.run_task,
                    instruction=instruction,
                    workspace_dir=workspace_dir,
                    target_files=target_files,
                    context_files=context_files,
                    task_type=task_type,
                    verify_cmd=verify_cmd,
                    preferred_worker=w.key,
                    max_local_retries=0,
                    auto_apply=False,
                    task_id=f"racer-{w.key}",
                    run_id=run_id,
                    _ready_cache=ready,
                ): w.key
                for w in racers
            }
            for fut in as_completed(futs):
                res = fut.result()
                outcomes.append({
                    "worker": futs[fut],
                    "status": res.get("status"),
                    "attempts": res.get("attempts", []),
                })
                if res.get("status") == "passed" and winner is None:
                    winner = res

        if winner is not None:
            applied_res = (
                self.apply_result(run_id, winner["task_id"], workspace_dir)
                if auto_apply
                else {"applied": False}
            )
            return {
                "status": "passed",
                "run_id": run_id,
                "winner_worker": winner["worker"],
                "winner_slot": winner["slot"],
                "winner_model": winner["model"],
                "wall_seconds": round(time.monotonic() - started, 2),
                "applied": applied_res.get("applied", False),
                "applied_files": applied_res.get("applied_files", []),
                "diff": winner.get("diff", ""),
                "verify_output": winner.get("verify_output", "PASS"),
                "racers": outcomes,
            }

        return {
            "status": "all_failed",
            "run_id": run_id,
            "wall_seconds": round(time.monotonic() - started, 2),
            "racers": outcomes,
        }

    def local_scout(
        self,
        query: str,
        files: list[str],
        workspace_dir: str,
        preferred_worker: Optional[str] = None,
        _ready_cache: Optional[dict[str, LocalWorker]] = None,
    ) -> dict[str, Any]:
        """Use a fast local LLM to summarize files / extract interfaces so cloud API tokens are saved."""
        workspace = Path(workspace_dir).resolve()
        if _ready_cache is not None:
            ready = _ready_cache
        else:
            ready, _ = self._ready_workers()
        if not ready:
            return {"status": "no_workers", "error": "No local LLM endpoints ready."}

        stats = load_capability_stats(self.profile_path)
        worker = self._pick_worker(ready, "scout", stats, preferred_worker=preferred_worker)
        if not worker:
            return {"status": "no_workers", "error": "No suitable local worker available."}

        ctx_budget = max(6000, int((worker.context_limit - 1800) * 2.8))
        per_file_cap = max(800, ctx_budget // max(1, min(len(files), 15)))
        excerpts: list[str] = []
        used = 0
        for raw in files[:15]:
            try:
                rel = _validate_rel_path(raw, workspace)
            except ValueError:
                continue
            fp = workspace / rel
            if fp.is_file():
                avail = ctx_budget - used
                if avail <= 200:
                    break
                cap = min(per_file_cap, avail)
                body = fp.read_text(encoding="utf-8", errors="replace")
                if len(body) > cap:
                    body = body[:cap] + "\n... [truncated]"
                excerpts.append(f"=== {rel} ===\n{body}")
                used += len(body) + len(rel) + 16

        if not excerpts:
            return {"status": "error", "error": "No readable files matched."}

        messages = [
            {
                "role": "system",
                "content": (
                    "You are a concise read-only codebase scout. Answer the architect's question accurately "
                    "citing exact file paths, function/class names, line behavior, and risks. Keep under 350 words."
                ),
            },
            {"role": "user", "content": f"QUESTION:\n{query}\n\nFILES:\n" + "\n\n".join(excerpts)},
        ]
        slot_lock = self._get_slot_lock(worker.slot)
        with slot_lock:
            res = self._call_local_llm(worker, messages, max_tokens=1200, timeout=120)

        return {
            "status": "ok",
            "worker": worker.key,
            "slot": worker.slot,
            "model": worker.model,
            "elapsed_s": res["elapsed_s"],
            "tok_s": res["tok_s"],
            "summary": res["text"].strip(),
        }

    def apply_result(self, run_id: str, task_id: str, workspace_dir: str) -> dict[str, Any]:
        """Atomically apply staged candidate files from a previous fleet run into workspace_dir."""
        workspace = Path(workspace_dir).resolve()
        stage_dir = (self.staging_root / run_id / task_id).resolve()
        if not stage_dir.is_relative_to(self.staging_root.resolve()) or not (stage_dir / "meta.json").is_file():
            return {"status": "error", "applied": False, "error": f"Staged result not found: {run_id}/{task_id}"}
        meta = json.loads((stage_dir / "meta.json").read_text(encoding="utf-8"))
        applied: list[str] = []
        for rel, expected_hash in meta.get("files", {}).items():
            clean = _validate_rel_path(rel)
            src = stage_dir / "files" / clean
            raw = src.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected_hash:
                return {"status": "error", "applied": False, "error": f"Checksum mismatch on staged file {clean}"}
            _atomic_write(workspace / clean, raw)
            applied.append(clean)
        return {"status": "applied", "applied": True, "run_id": run_id, "task_id": task_id, "applied_files": applied}

    def control_node(self, slot: str, action: str, model: Optional[str] = None) -> dict[str, Any]:
        """Start/stop a local laptop service via the verified control_center ServiceManager."""
        if slot not in ("asus", "i7", "i9", "gpu2"):
            return {"status": "error", "error": f"Unknown slot: {slot}. Use one of: asus, i7, i9, gpu2"}
        if action not in ("start", "stop"):
            return {"status": "error", "error": "Supported actions: start, stop"}
        try:
            from control_center.app import DEFAULTS
            from control_center.backend import ServiceManager
            from control_center.registry import EndpointRegistry

            reg = EndpointRegistry(PROJECT_ROOT)
            cfg = dict(DEFAULTS)
            sm = ServiceManager(reg, cfg)
            ok, reason = sm.capability(slot)
            if not ok:
                return {"status": "error", "slot": slot, "error": reason}
            sm.action(slot, action)
            return {"status": "ok", "slot": slot, "action": action, "detail": f"{action} executed on {slot}"}
        except Exception as exc:
            return {"status": "error", "slot": slot, "error": str(exc)}
