"""Structured Worker & Analyzer Issue/Blocker System (Issue-First Ladder).

Replan is reserved as a last resort. When a worker or analyzer encounters a
missing datasheet/reference file, missing prerequisite step, ambiguous spec,
disabled tool/MCP, or fatal conflict, it raises a structured Issue in
`.fleet/issues.json` (preserving any partial work on disk) instead of burning
retries or blindly splitting the task.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import threading
import time
from typing import Any

from orchestrator.state import atomic_write_json, atomic_write_text, file_lock, load_json_safe

_ISSUES_LOCK = threading.RLock()

ISSUE_TYPES: tuple[str, ...] = (
    "MISSING_INPUT",
    "MISSING_REFERENCE",
    "MISSING_STEP",
    "MISSING_DEP",
    "TOOL_OR_MCP_MISSING",
    "CODE_BUG",
    "VERIFY_FAILED",
    "ENDPOINT_LIMIT",
    "INFRA",
    "FATAL_CONFLICT",
    "AMBIGUOUS_PROMPT",
    "TOO_COMPLEX",
)

# Short UI pills: type -> (pill_text, bg_hex, fg_hex)
ERROR_TYPE_PILLS: dict[str, tuple[str, str, str]] = {
    "MISSING_INPUT": ("INPUT", "#78350F", "#FDE68A"),
    "MISSING_REFERENCE": ("REF", "#7C2D12", "#FED7AA"),
    "MISSING_CONTEXT": ("REF", "#7C2D12", "#FED7AA"),
    "MISSING_STEP": ("STEP", "#4C1D95", "#DDD6FE"),
    "MISSING_DEP": ("DEP", "#4C1D95", "#DDD6FE"),
    "TOOL_OR_MCP_MISSING": ("MCP", "#78350F", "#FDE68A"),
    "MCP_DISABLED": ("MCP", "#78350F", "#FDE68A"),
    "UNSUPPORTED_CAPABILITY": ("FATAL", "#7F1D1D", "#FCA5A5"),
    "CODE_BUG": ("BUG", "#7F1D1D", "#FCA5A5"),
    "VERIFY_FAILED": ("CHECK", "#581C87", "#F5D0FE"),
    "ENDPOINT_LIMIT": ("INFRA", "#1E3A5F", "#93C5FD"),
    "INFRA": ("INFRA", "#1E3A5F", "#93C5FD"),
    "FATAL_CONFLICT": ("FATAL", "#7F1D1D", "#FEE2E2"),
    "AMBIGUOUS_PROMPT": ("AMBIG", "#78350F", "#FDE68A"),
    "TOO_COMPLEX": ("COMPLEX", "#581C87", "#E9D5FF"),
}

# Issue types that MUST pause the branch as `needs_input` (without burning retry budget)
NEEDS_INPUT_TYPES = frozenset({
    "MISSING_INPUT",
    "MISSING_REFERENCE",
    "MISSING_CONTEXT",
    "MISSING_STEP",
    "MISSING_DEP",
    "AMBIGUOUS_PROMPT",
})

# Issue types that MUST halt the branch as `blocked_fatal` (never auto-replan)
FATAL_TYPES = frozenset({
    "FATAL_CONFLICT",
    "UNSUPPORTED_CAPABILITY",
})

# Categories where auto-replan is explicitly forbidden (Replan = Last Resort!)
NON_REPLAN_CATEGORIES = frozenset({
    "MISSING_INPUT",
    "MISSING_REFERENCE",
    "MISSING_CONTEXT",
    "MISSING_STEP",
    "MISSING_DEP",
    "TOOL_OR_MCP_MISSING",
    "MCP_DISABLED",
    "UNSUPPORTED_CAPABILITY",
    "FATAL_CONFLICT",
    "AMBIGUOUS_PROMPT",
    "CODE_BUG",
    "VERIFY_FAILED",
    "ENDPOINT_LIMIT",
    "INFRA",
})

WORKER_ISSUE_PROMPT_INSTRUCTIONS = (
    "BLOCKER / MISSING DATA RULE (DO NOT GUESS OR FABRICATE):\n"
    "If you are missing a crucial datasheet, reference file, library/footprint, pinmap, credential, "
    "prerequisite artifact, or hit a fatal spec conflict that prevents completing this task accurately, "
    "do NOT fabricate placeholder values. Emit this block instead:\n"
    "===ISSUE===\n"
    "type: MISSING_REFERENCE | MISSING_INPUT | MISSING_STEP | AMBIGUOUS_PROMPT | FATAL_CONFLICT\n"
    "severity: blocker | warning\n"
    "title: Short summary of the blocker\n"
    "needed: Exact file path, datasheet, answer, or decision needed to resume\n"
    "default_suggestion: Optional recommended default the user can accept\n"
    "===END_ISSUE==="
)


def normalize_issue_type(raw: str) -> str:
    t = str(raw or "").strip().upper().replace("-", "_").replace(" ", "_")
    if t == "MISSING_CONTEXT":
        return "MISSING_REFERENCE"
    if t in ("MCP_DISABLED", "MISSING_MCP", "MISSING_TOOL"):
        return "TOOL_OR_MCP_MISSING"
    if t in ("TIMEOUT", "RATE_LIMIT", "QUOTA"):
        return "INFRA"
    if t in ISSUE_TYPES:
        return t
    if t in ("UNSUPPORTED_CAPABILITY",):
        return "FATAL_CONFLICT"
    return "MISSING_INPUT"


def error_type_pill(error_type: str) -> tuple[str, str, str]:
    key = str(error_type or "").strip().upper()
    if not key:
        return ("", "", "")
    return ERROR_TYPE_PILLS.get(key, (key[:8], "#334155", "#E2E8F0"))


def should_allow_auto_replan(diag_category: str, open_issue_count: int = 0) -> bool:
    """Strict Replan-as-Last-Resort guardrail.

    Returns True ONLY when there are no open unresolved issues AND either:
      - diagnosis explicitly classified the task as `TOO_COMPLEX`, OR
      - `diag_category` is empty (e.g., max retries exhausted with no specific non-replan blocker).
    """
    if int(open_issue_count or 0) > 0:
        return False
    cat = str(diag_category or "").strip().upper()
    if not cat:
        return True
    if cat == "TOO_COMPLEX":
        return True
    if cat in NON_REPLAN_CATEGORIES:
        return False
    return False


_ISSUE_RE = re.compile(r"===ISSUE===\s*(.*?)\s*===END_ISSUE===", re.DOTALL | re.IGNORECASE)


def parse_issue_block(text: str) -> dict[str, Any] | None:
    """Extract the first `===ISSUE=== ... ===END_ISSUE===` block outside `<think>` tags."""
    if not text:
        return None
    cleaned = re.sub(r"<think>.*?</think>", "", str(text), flags=re.DOTALL | re.IGNORECASE)
    # Also strip trailing unclosed <think>
    m_open = re.search(r"<think>", cleaned, flags=re.IGNORECASE)
    if m_open:
        cleaned = cleaned[:m_open.start()]
    m = _ISSUE_RE.search(cleaned)
    if not m:
        return None
    body = m.group(1)
    fields: dict[str, str] = {}
    cur_key = ""
    for line in body.splitlines():
        kv = re.match(r"^\s*([a-zA-Z_]+)\s*:\s*(.*)$", line)
        if kv:
            k = kv.group(1).strip().lower()
            v = kv.group(2).strip()
            if k in ("type", "error_type", "severity", "title", "needed", "default_suggestion", "default", "evidence"):
                cur_key = k
                fields[k] = v
                continue
        if cur_key and line.strip():
            fields[cur_key] = (fields[cur_key] + " " + line.strip()).strip()
    title = fields.get("title") or fields.get("needed") or ""
    if not title:
        return None
    raw_type = fields.get("type") or fields.get("error_type") or "MISSING_INPUT"
    sev = fields.get("severity", "blocker").strip().lower()
    if sev not in ("blocker", "warning"):
        sev = "blocker"
    return {
        "type": normalize_issue_type(raw_type),
        "severity": sev,
        "title": title[:240],
        "needed": (fields.get("needed") or title)[:600],
        "default_suggestion": (fields.get("default_suggestion") or fields.get("default") or "")[:400],
        "evidence": (fields.get("evidence") or "")[:600],
    }


def _issue_dedup_key(task_id: str, issue_type: str, title: str) -> str:
    norm = re.sub(r"\s+", " ", f"{task_id}|{issue_type}|{title}".strip().lower())
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


class IssueStore:
    """Thread- and process-safe store for `.fleet/issues.json` and `.fleet/ISSUES.md`."""

    def __init__(self, workspace_dir: str | Path):
        self.workspace = Path(workspace_dir).resolve()
        self.issues_path = self.workspace / ".fleet" / "issues.json"
        self.issues_md_path = self.workspace / ".fleet" / "ISSUES.md"

    def _load_locked(self) -> dict[str, Any]:
        data = load_json_safe(self.issues_path, {})
        if not isinstance(data, dict):
            data = {}
        items = data.get("issues")
        if not isinstance(items, list):
            items = []
        return {"version": 1, "issues": items, "updated_at": float(data.get("updated_at") or 0.0)}

    def _save_locked(self, data: dict[str, Any]) -> None:
        data["updated_at"] = time.time()
        atomic_write_json(self.issues_path, data)
        self._sync_md_locked(data)

    def _sync_md_locked(self, data: dict[str, Any]) -> None:
        issues = list(data.get("issues") or [])
        open_items = [i for i in issues if str(i.get("status") or "open") == "open"]
        resolved_items = [i for i in issues if str(i.get("status") or "") == "resolved"]
        lines = [
            "# Fleet Task Issues & Blockers",
            "",
            f"- **Open:** {len(open_items)}  |  **Resolved:** {len(resolved_items)}",
            "",
            "## Open Issues",
            "",
        ]
        if not open_items:
            lines.append("_No open issues._")
        else:
            for it in open_items:
                lines.extend([
                    f"### [{it.get('id')}] `{it.get('type')}` — {it.get('task_id')}: {it.get('title')}",
                    f"- **Source:** `{it.get('source', 'worker')}` | **Severity:** `{it.get('severity', 'blocker')}`",
                    f"- **Needed:** {it.get('needed', '')}",
                ])
                if it.get("default_suggestion"):
                    lines.append(f"- **Default Suggestion:** {it['default_suggestion']}")
                if it.get("evidence"):
                    lines.append(f"- **Evidence:** {str(it['evidence'])[:280]}")
                lines.append("")
        if resolved_items:
            lines.extend(["", "## Resolved Issues", ""])
            for it in resolved_items[-30:]:
                att = ", ".join(it.get("attached_files") or [])
                extra = f" (files: {att})" if att else ""
                lines.append(
                    f"- ~~[{it.get('id')}] `{it.get('type')}` ({it.get('task_id')})~~: {it.get('title')} "
                    f"→ **Resolution:** {it.get('resolution', '')}{extra}"
                )
        try:
            atomic_write_text(self.issues_md_path, "\n".join(lines).rstrip() + "\n")
        except OSError:
            pass

    def list_issues(self, task_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        data = self._load_locked()
        out = list(data.get("issues") or [])
        if task_id:
            out = [i for i in out if str(i.get("task_id") or "") == str(task_id)]
        if status:
            want = str(status).lower()
            out = [i for i in out if str(i.get("status") or "open").lower() == want]
        return out

    def open_issues_for_task(self, task_id: str) -> list[dict[str, Any]]:
        return self.list_issues(task_id=task_id, status="open")

    def open_counts_by_task(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for it in self.list_issues(status="open"):
            tid = str(it.get("task_id") or "")
            if tid:
                counts[tid] = counts.get(tid, 0) + 1
        return counts

    def raise_issue(
        self,
        task_id: str,
        issue_type: str,
        title: str,
        needed: str,
        *,
        severity: str = "blocker",
        source: str = "worker",
        default_suggestion: str = "",
        evidence: str = "",
    ) -> dict[str, Any]:
        itype = normalize_issue_type(issue_type)
        sev = "warning" if str(severity).lower() == "warning" else "blocker"
        clean_title = str(title or "").strip()[:240]
        clean_needed = str(needed or clean_title).strip()[:600]
        dkey = _issue_dedup_key(task_id, itype, clean_title)
        now = time.time()
        with _ISSUES_LOCK, file_lock(self.issues_path):
            data = self._load_locked()
            issues = data["issues"]
            for existing in issues:
                if existing.get("status") == "open" and existing.get("dedup_key") == dkey:
                    existing["count"] = int(existing.get("count") or 1) + 1
                    existing["updated_at"] = now
                    if evidence:
                        existing["evidence"] = str(evidence)[:600]
                    self._save_locked(data)
                    return dict(existing)
            seq = len(issues) + 1
            iid = f"iss-{seq}"
            rec: dict[str, Any] = {
                "id": iid,
                "task_id": str(task_id),
                "type": itype,
                "severity": sev,
                "status": "open",
                "source": str(source or "worker"),
                "title": clean_title,
                "needed": clean_needed,
                "default_suggestion": str(default_suggestion or "").strip()[:400],
                "evidence": str(evidence or "").strip()[:600],
                "resolution": "",
                "resolved_by": "",
                "attached_files": [],
                "dedup_key": dkey,
                "count": 1,
                "created_at": now,
                "updated_at": now,
                "resolved_at": 0.0,
            }
            issues.append(rec)
            self._save_locked(data)
            return dict(rec)

    def resolve_issue(
        self,
        issue_id: str,
        *,
        resolution: str = "",
        resolved_by: str = "user",
        attached_files: list[str] | None = None,
        accept_default: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        with _ISSUES_LOCK, file_lock(self.issues_path):
            data = self._load_locked()
            for it in data["issues"]:
                if str(it.get("id") or "") == str(issue_id):
                    final_res = str(resolution or "").strip()
                    if accept_default and not final_res:
                        final_res = str(it.get("default_suggestion") or "Proceed using recommended default.").strip()
                    it["status"] = "resolved"
                    it["resolution"] = final_res[:1000]
                    it["resolved_by"] = str(resolved_by or "user")
                    it["attached_files"] = [str(f).strip() for f in (attached_files or []) if str(f).strip()]
                    it["resolved_at"] = now
                    it["updated_at"] = now
                    self._save_locked(data)
                    return dict(it)
        raise KeyError(f"Issue not found: {issue_id}")

    def format_resolved_issues_for_prompt(self, task_id: str) -> str:
        resolved = self.list_issues(task_id=task_id, status="resolved")
        if not resolved:
            return ""
        lines = ["RESOLVED ISSUES & USER-SUPPLIED DATA (USE THIS — DO NOT RE-ASK OR DISCARD PRIOR WORK):"]
        for it in resolved[-10:]:
            att = [str(f) for f in (it.get("attached_files") or []) if f]
            att_txt = f" | Attached file(s): {', '.join(att)}" if att else ""
            lines.append(
                f"- [{it.get('id')}] ({it.get('type')}) {it.get('title')}: "
                f"{it.get('resolution') or 'resolved'}{att_txt}"
            )
        return "\n".join(lines)
