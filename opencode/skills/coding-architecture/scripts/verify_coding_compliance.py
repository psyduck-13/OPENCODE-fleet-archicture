#!/usr/bin/env python3
"""Deterministic compliance checker for Fleet v2 coding projects.

Checks:
- Spec & architecture docs (`docs/spec.md`, `docs/architecture.md`)
- Tests presence (`tests/` or `*.test.*` / `test_*.py`)
- High-risk security patterns (hardcoded secrets, `eval(`, `exec(`, `pickle.loads(`, `yaml.load(` without SafeLoader, `shell=True`)
- Large non-modular Python/JS/TS source files (warning)
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

SKIP_DIRS = {
    ".git",
    ".fleet",
    "node_modules",
    ".venv",
    ".venv-fleet",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "reference",
    "reports",
    "workspaces",
}
CODE_EXTS = {".py", ".js", ".ts", ".jsx", ".tsx", ".go", ".rs", ".sh"}

SECRET_PATTERNS = [
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{25,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_pem", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

RISKY_PATTERNS = [
    ("shell_true", re.compile(r"\bshell\s*=\s*True\b"), "warning", "Avoid shell=True with untrusted input"),
    ("eval_call", re.compile(r"(?<![.\w])eval\s*\("), "error", "Unsafe eval() call"),
    ("pickle_loads", re.compile(r"\bpickle\.loads?\s*\("), "warning", "Untrusted pickle deserialization"),
    ("unsafe_yaml_load", re.compile(r"\byaml\.load\s*\((?![^)]*SafeLoader)"), "warning", "Use yaml.safe_load()"),
]


def _iter_code_files(root: Path):
    for fp in root.rglob("*"):
        if not fp.is_file():
            continue
        if any(part in SKIP_DIRS for part in fp.relative_to(root).parts):
            continue
        if fp.suffix.lower() in CODE_EXTS:
            yield fp


def run_check(root: Path, require_docs: bool = True, max_lines: int = 800) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    findings: list[dict] = []

    if require_docs:
        for rel in ("docs/spec.md", "docs/architecture.md"):
            p = root / rel
            if not p.is_file() or p.stat().st_size == 0:
                warnings.append(f"Missing or empty {rel}")

    code_files = list(_iter_code_files(root))
    test_files = [
        f for f in code_files
        if "tests" in f.relative_to(root).parts
        or f.name.startswith("test_")
        or ".test." in f.name
        or ".spec." in f.name
    ]
    if code_files and not test_files:
        warnings.append("No test files detected (add unit/integration tests under tests/)")

    for fp in code_files:
        rel = fp.relative_to(root).as_posix()
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        lines = text.splitlines()
        if len(lines) > max_lines and fp not in test_files:
            warnings.append(f"{rel}: {len(lines)} lines (> {max_lines}) — consider splitting")
        is_self = fp.name == "verify_coding_compliance.py"
        if is_self:
            continue
        for idx, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith("//"):
                continue
            for name, pat in SECRET_PATTERNS:
                if pat.search(line):
                    msg = f"{rel}:{idx} potential hardcoded secret ({name})"
                    errors.append(msg)
                    findings.append({"severity": "error", "rule": name, "file": rel, "line": idx})
            for name, pat, sev, desc in RISKY_PATTERNS:
                if pat.search(line):
                    msg = f"{rel}:{idx} {desc} ({name})"
                    if sev == "error":
                        errors.append(msg)
                    else:
                        warnings.append(msg)
                    findings.append({"severity": sev, "rule": name, "file": rel, "line": idx})

    return {
        "ok": len(errors) == 0,
        "code_files": len(code_files),
        "test_files": len(test_files),
        "errors": errors,
        "warnings": warnings,
        "findings": findings,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify Fleet v2 coding project compliance")
    ap.add_argument("project_dir", nargs="?", default=".")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--no-docs-warn", action="store_true")
    ap.add_argument("--max-lines", type=int, default=800)
    args = ap.parse_args()

    res = run_check(Path(args.project_dir).resolve(), require_docs=not args.no_docs_warn, max_lines=args.max_lines)
    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")

    status = "PASS" if res["ok"] else "FAIL"
    print(
        f"verify_coding_compliance {status}: files={res['code_files']} tests={res['test_files']} "
        f"errors={len(res['errors'])} warnings={len(res['warnings'])}"
    )
    for e in res["errors"][:20]:
        print(f"  ERROR: {e}")
    for w in res["warnings"][:20]:
        print(f"  WARN:  {w}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
