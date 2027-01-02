"""Automatic task-contract & datasheet-reference context injector for Fleet v2.

Prevents planning/specification errors (wrong CSV column names, sibling API drift,
missing datasheet schematic/layout refs) by deterministically attaching:
  1. Exact CSV headers + 1 real sample row for every `.csv` in `context_files`.
  2. Exact Python function/class signatures (via `ast.parse`) for sibling `.py` files.
  3. Structured `components_spec`, `connections_spec`, `placement_spec`, and `datasheet_refs`
     (PNG screenshot paths for vision/agentic endpoints; text sidecars for direct-HTTP coders).
"""
from __future__ import annotations

import ast
import csv
import json
from pathlib import Path
import re
from typing import Any

_MAX_SIDECAR_CHARS = 1600
_MAX_TOTAL_SPEC_CHARS = 4500


def _csv_header_summary(path: Path) -> str:
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            sample = next(reader, None)
        if not header:
            return ""
        lines = [f"- `{path.name}` exact headers: {header}"]
        if sample:
            clipped = [str(x)[:40] for x in sample[: len(header)]]
            lines.append(f"  sample row 1: {clipped}")
        return "\n".join(lines)
    except Exception:
        return ""


def _py_api_summary(path: Path) -> str:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return ""
    sigs: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            args = [a.arg for a in node.args.args]
            sigs.append(f"def {node.name}({', '.join(args)})")
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            methods = [
                f"{m.name}({', '.join(a.arg for a in m.args.args if a.arg != 'self')})"
                for m in node.body
                if isinstance(m, ast.FunctionDef) and not m.name.startswith("_")
            ]
            sigs.append(f"class {node.name}: {', '.join(methods[:6])}")
    if not sigs:
        return ""
    return f"- `{path.name}` public API: " + "; ".join(sigs[:10])


def build_task_spec_context(
    workspace_dir: str | Path,
    task: dict[str, Any],
    *,
    include_image_paths: bool = False,
) -> str:
    """Build a compact, exact specification packet appended to worker prompts."""
    ws = Path(workspace_dir).resolve()
    parts: list[str] = []

    # 1. Exact CSV headers & sibling Python API signatures from context_files
    ctx_files = [str(x).strip() for x in (task.get("context_files") or []) if str(x).strip()]
    schema_lines: list[str] = []
    for rel in ctx_files:
        if rel.startswith("/") or ".." in Path(rel).parts:
            continue
        fp = ws / rel
        if not fp.is_file() or fp.is_symlink():
            continue
        low = fp.suffix.lower()
        if low == ".csv":
            s = _csv_header_summary(fp)
            if s:
                schema_lines.append(s)
        elif low == ".py":
            s = _py_api_summary(fp)
            if s:
                schema_lines.append(s)
    if schema_lines:
        parts.append("EXACT INPUT SCHEMAS (DO NOT GUESS COLUMN/API NAMES):\n" + "\n".join(schema_lines))

    # 2. Detailed hardware/component/connection/placement specs frozen during planning
    for key, heading in (
        ("components_spec", "REQUIRED COMPONENTS SPEC"),
        ("connections_spec", "REQUIRED CONNECTIONS SPEC"),
        ("placement_spec", "PLACEMENT & LAYOUT CONSTRAINTS"),
    ):
        val = task.get(key)
        if not val:
            continue
        if isinstance(val, list):
            lines = [
                f"- {json.dumps(x) if isinstance(x, dict) else str(x)}"
                for x in val[:25]
            ]
            parts.append(f"{heading}:\n" + "\n".join(lines))
        else:
            parts.append(f"{heading}:\n{str(val)[:1000]}")

    # 2b. Auto-inject matching v2 datasheet_checklist.json contract slices (power/strap/mode/calc)
    chk_path = ws / "docs" / "datasheet_checklist.json"
    if chk_path.is_file() and not chk_path.is_symlink():
        try:
            chk = json.loads(chk_path.read_text(encoding="utf-8"))
            want_ids = {str(x).strip() for x in (task.get("spec_ids") or []) if str(x).strip()}
            task_blob = " ".join([
                str(task.get("title") or ""),
                str(task.get("instruction") or ""),
                json.dumps(task.get("components_spec") or []),
            ])
            task_refs = set(re.findall(r"\b(?:U|J|Y|R|C|L)\d+\b", task_blob))
            ds_contract_lines: list[str] = []
            for ic in chk.get("ics") or []:
                iref = str(ic.get("ref") or "")
                for key_sec, lbl in (
                    ("power_pins", "PWR"),
                    ("strapping_pins", "STRAP"),
                    ("mode_pins", "MODE"),
                ):
                    for item in ic.get(key_sec) or []:
                        sid = str(item.get("id") or "")
                        if (want_ids and sid in want_ids) or (not want_ids and iref in task_refs):
                            ds_contract_lines.append(f"- [{lbl}] {iref}.{item.get('pin', '?')} ({item.get('name', '')}): {json.dumps(item)}")
            for calc_key, lbl in (
                ("dividers", "DIV"),
                ("crystal_calcs", "XTAL"),
                ("rc_delays", "RC"),
                ("led_limits", "LED"),
                ("coupled_requirements", "COUPLED"),
            ):
                for item in chk.get(calc_key) or []:
                    sid = str(item.get("id") or "")
                    if want_ids and sid in want_ids:
                        ds_contract_lines.append(f"- [{lbl}] {json.dumps(item)}")
            if ds_contract_lines:
                parts.append(
                    "FROZEN DATASHEET CONTRACT (v2 — implement exact voltages, polarities & math):\n"
                    + "\n".join(ds_contract_lines[:20])
                )
        except Exception:
            pass

    # 3. Datasheet screenshot / text sidecar packet (endpoint-aware!)
    ds_refs = list(task.get("datasheet_refs") or [])
    if ds_refs:
        ds_lines: list[str] = []
        for ref in ds_refs[:8]:
            if not isinstance(ref, dict):
                continue
            label = f"{ref.get('doc_id') or ref.get('file') or 'datasheet'} p.{ref.get('page', '?')}"
            fig = str(ref.get("figure") or "").strip()
            if fig:
                label += f" ({fig})"
            if include_image_paths and ref.get("png"):
                ds_lines.append(f"- [IMAGE] {label}: `{ref['png']}`")
            else:
                ds_lines.append(f"- [REF] {label}: source `{ref.get('file', '')}`")
            trel = str(ref.get("text_file") or "").strip()
            if trel and not trel.startswith("/") and ".." not in Path(trel).parts:
                tp = ws / trel
                if tp.is_file() and not tp.is_symlink():
                    txt = tp.read_text(encoding="utf-8", errors="replace").strip()
                    if txt:
                        ds_lines.append("  text excerpt: " + re.sub(r"\s+", " ", txt)[:_MAX_SIDECAR_CHARS // 3])
        if ds_lines:
            hdr = (
                "DATASHEET REFERENCE SCREENSHOTS & EXCERPTS (inspect PNGs visually before wiring):"
                if include_image_paths
                else "DATASHEET REFERENCE EXCERPTS (extracted from schematic/layout pages):"
            )
            parts.append(hdr + "\n" + "\n".join(ds_lines))

    joined = "\n\n".join(parts).strip()
    if len(joined) > _MAX_TOTAL_SPEC_CHARS:
        joined = joined[:_MAX_TOTAL_SPEC_CHARS] + "\n... [spec context truncated to budget]"
    return joined


def is_spec_gap_error(error_text: str) -> bool:
    """Detect errors caused by omitted/mismatched planning specs rather than worker logic bugs."""
    low = str(error_text or "").lower()
    markers = (
        "keyerror:",
        "modulenotfounderror:",
        "no module named",
        "absent section",
        "missing required header",
        "pin-count mismatch",
        "symbol '",
        "not found in library",
        "missing datasheet checklist",
        "external nor flash",
        "bom ref",
        "no such file or directory",
        "strict_model=true",
    )
    return any(m in low for m in markers)
