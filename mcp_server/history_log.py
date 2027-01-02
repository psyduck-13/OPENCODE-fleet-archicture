"""Continuous execution & verification history log for Fleet v2.

Appends every task/check outcome to `~/.config/fleet-v2/task_history.jsonl` and
maintains an atomic aggregated summary at `~/.config/fleet-v2/task_history_summary.json`
tracking success rate, failure rate, average latency, and efficiency score per
(role, endpoint, model) — enabling data-driven future auto-assignment.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from typing import Any

from orchestrator.state import atomic_write_json, file_lock, load_json_safe

_HIST_LOCK = threading.Lock()
DEFAULT_HISTORY_PATH = Path.home() / ".config" / "fleet-v2" / "task_history.jsonl"
DEFAULT_SUMMARY_PATH = Path.home() / ".config" / "fleet-v2" / "task_history_summary.json"
MAX_HISTORY_JSONL_BYTES = 5 * 1024 * 1024


def _efficiency_score(success_rate: float, avg_elapsed_s: float) -> float:
    """Simple 0–100 score balancing reliability (weight 80) and speed (weight 20)."""
    speed_bonus = 20.0 / (1.0 + max(0.0, avg_elapsed_s) / 30.0)
    return round(min(100.0, (success_rate * 80.0) + speed_bonus), 1)


def record_outcome(
    *,
    phase: str,
    task_id: str,
    role: str,
    endpoint: str,
    model: str,
    status: str,
    elapsed_s: float,
    attempts: int = 1,
    skills_needed: list[str] | None = None,
    error: str = "",
    history_path: Path = DEFAULT_HISTORY_PATH,
    summary_path: Path = DEFAULT_SUMMARY_PATH,
) -> dict[str, Any]:
    """Append one outcome event to JSONL and update the per-(role, endpoint, model) summary."""
    role_k = str(role or "general").strip().lower() or "general"
    ep_k = str(endpoint or "unknown").strip().lower() or "unknown"
    model_k = str(model or ep_k).strip() or ep_k
    passed = str(status or "").lower() == "passed"
    event = {
        "ts": round(time.time(), 3),
        "phase": str(phase or "execute"),
        "task_id": str(task_id or ""),
        "role": role_k,
        "skills_needed": list(skills_needed or []),
        "endpoint": ep_k,
        "model": model_k,
        "status": str(status or "failed"),
        "passed": passed,
        "elapsed_s": round(max(0.0, float(elapsed_s or 0.0)), 2),
        "attempts": max(0, int(attempts or 0)),
        "error": str(error or "")[:300],
    }

    with _HIST_LOCK, file_lock(summary_path):
        try:
            history_path.parent.mkdir(parents=True, exist_ok=True)
            if history_path.is_file() and history_path.stat().st_size > MAX_HISTORY_JSONL_BYTES:
                tail_lines = history_path.read_text(encoding="utf-8", errors="replace").splitlines()[-5000:]
                history_path.write_text("\n".join(tail_lines) + "\n", encoding="utf-8")
            with history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event) + "\n")
        except Exception:
            pass

        summary = load_json_safe(summary_path, {"version": 1, "by_role": {}})
        by_role = summary.setdefault("by_role", {})
        role_bucket = by_role.setdefault(role_k, {})
        key = f"{ep_k}::{model_k}"
        rec = role_bucket.get(key) or {
            "endpoint": ep_k,
            "model": model_k,
            "total": 0,
            "passed": 0,
            "failed": 0,
            "total_elapsed_s": 0.0,
            "total_attempts": 0,
        }
        rec["total"] = int(rec.get("total", 0)) + 1
        if passed:
            rec["passed"] = int(rec.get("passed", 0)) + 1
        else:
            rec["failed"] = int(rec.get("failed", 0)) + 1
        rec["total_elapsed_s"] = round(float(rec.get("total_elapsed_s", 0.0)) + event["elapsed_s"], 2)
        rec["total_attempts"] = int(rec.get("total_attempts", 0)) + event["attempts"]
        total = max(1, rec["total"])
        sr = rec["passed"] / total
        avg_e = rec["total_elapsed_s"] / total
        rec["success_rate"] = round(sr * 100.0, 1)
        rec["failure_rate"] = round((rec["failed"] / total) * 100.0, 1)
        rec["avg_elapsed_s"] = round(avg_e, 2)
        rec["avg_attempts"] = round(rec["total_attempts"] / total, 2)
        rec["efficiency_score"] = _efficiency_score(sr, avg_e)
        rec["last_status"] = event["status"]
        rec["updated_at"] = event["ts"]
        role_bucket[key] = rec
        summary["updated_at"] = event["ts"]
        try:
            atomic_write_json(summary_path, summary)
        except Exception:
            pass
    return event


def get_history_summary(
    role: str = "",
    summary_path: Path = DEFAULT_SUMMARY_PATH,
) -> dict[str, Any]:
    summary = load_json_safe(summary_path, {"version": 1, "by_role": {}})
    by_role = summary.get("by_role") or {}
    if role:
        rk = role.strip().lower()
        entries = sorted(
            (by_role.get(rk) or {}).values(),
            key=lambda r: (float(r.get("efficiency_score", 0.0)), int(r.get("passed", 0))),
            reverse=True,
        )
        return {"role": rk, "entries": entries}
    return {"version": 1, "updated_at": summary.get("updated_at"), "by_role": by_role}


def recommend_endpoints(
    role: str,
    available_endpoint_ids: list[str] | None = None,
    top_k: int = 3,
    summary_path: Path = DEFAULT_SUMMARY_PATH,
) -> list[dict[str, Any]]:
    """Return top-ranked endpoints for a given role based on measured task history."""
    entries = get_history_summary(role, summary_path=summary_path).get("entries", [])
    if available_endpoint_ids is not None:
        allowed = {str(e).strip().lower() for e in available_endpoint_ids}
        entries = [e for e in entries if str(e.get("endpoint") or "").lower() in allowed]
    return entries[:max(1, int(top_k))]
