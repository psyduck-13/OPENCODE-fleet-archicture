#!/usr/bin/env python3
"""Render exact datasheet schematic, layout, and pinout pages to per-task PNG + text packets.

Zero Python third-party dependencies: uses system `pdftoppm`, `pdfinfo`, and `pdftotext`.
Produces:
  docs/refs/<task_id>/<doc_id>_p<page>.png   (for vision / agentic endpoints)
  docs/refs/<task_id>/<doc_id>_p<page>.txt   (compact sidecar text for direct-HTTP coding workers)
  docs/refs/<task_id>/manifest.json          (exact citations, sha256, figure labels, paths)

Usage:
  python3 extract_datasheet_refs.py <workspace_dir> --task p4_mcu \
      --pdf reference/datasheets/esp32-p4_datasheet_en.pdf --pages 36,37 --id esp32-p4 --figure "Strapping & Boot"
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _pdf_page_count(pdf_path: Path) -> int:
    if not shutil.which("pdfinfo"):
        return 0
    r = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True, timeout=15)
    m = re.search(r"^Pages:\s*(\d+)", r.stdout or "", re.M)
    return int(m.group(1)) if m else 0


def extract_refs(
    workspace_dir: str | Path,
    task_id: str,
    pdf_rel: str,
    pages: list[int],
    *,
    doc_id: str = "",
    figure: str = "",
    dpi: int = 150,
    max_text_chars: int = 3000,
) -> dict[str, Any]:
    ws = Path(workspace_dir).resolve()
    pdf_p = Path(pdf_rel) if Path(pdf_rel).is_absolute() else (ws / pdf_rel)
    if not pdf_p.is_file():
        return {"ok": False, "error": f"PDF not found: {pdf_rel}", "items": []}
    if not shutil.which("pdftoppm"):
        return {"ok": False, "error": "pdftoppm not found on PATH (install poppler-utils).", "items": []}

    safe_tid = re.sub(r"[^A-Za-z0-9_.-]+", "_", task_id.strip() or "task")
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", (doc_id or pdf_p.stem).strip())
    out_dir = ws / "docs" / "refs" / safe_tid
    out_dir.mkdir(parents=True, exist_ok=True)

    total_pages = _pdf_page_count(pdf_p)
    pdf_sha = _sha256(pdf_p)
    manifest_p = out_dir / "manifest.json"
    existing: dict[str, Any] = {}
    if manifest_p.is_file():
        try:
            existing = json.loads(manifest_p.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    items: list[dict[str, Any]] = list(existing.get("refs") or [])
    by_key = {(x.get("doc_id"), x.get("page")): idx for idx, x in enumerate(items)}
    added: list[dict[str, Any]] = []
    errors: list[str] = []

    for pg in pages:
        if pg < 1 or (total_pages > 0 and pg > total_pages):
            errors.append(f"Page {pg} out of range (1..{total_pages}) for {pdf_rel}")
            continue
        stem = out_dir / f"{safe_id}_p{pg}"
        r = subprocess.run(
            ["pdftoppm", "-png", "-r", str(int(dpi)), "-singlefile", "-f", str(pg), "-l", str(pg), str(pdf_p), str(stem)],
            capture_output=True,
            text=True,
            timeout=45,
        )
        png_p = Path(f"{stem}.png")
        if r.returncode != 0 or not png_p.is_file() or png_p.stat().st_size == 0:
            errors.append(f"pdftoppm failed for {pdf_rel} p{pg}: {(r.stderr or r.stdout)[:200]}")
            continue

        txt_p = Path(f"{stem}.txt")
        excerpt = ""
        if shutil.which("pdftotext"):
            rt = subprocess.run(
                ["pdftotext", "-f", str(pg), "-l", str(pg), str(pdf_p), "-"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if rt.returncode == 0:
                raw_t = (rt.stdout or "").strip()
                excerpt = raw_t[:max_text_chars]
                txt_p.write_text(excerpt, encoding="utf-8")

        # Preserve clean workspace-relative path even when reference/ is a symlink into a sibling folder
        if not Path(pdf_rel).is_absolute() and not str(pdf_rel).startswith(".."):
            rel_pdf = str(Path(pdf_rel).as_posix())
        elif pdf_p.resolve().is_relative_to(ws):
            rel_pdf = str(pdf_p.resolve().relative_to(ws).as_posix())
        else:
            rel_pdf = str(pdf_p)
        rec = {
            "doc_id": safe_id,
            "file": rel_pdf,
            "pdf_sha256": pdf_sha,
            "page": int(pg),
            "figure": figure or f"Page {pg}",
            "png": str(png_p.relative_to(ws)),
            "png_bytes": png_p.stat().st_size,
            "png_sha256": _sha256(png_p),
            "text_file": str(txt_p.relative_to(ws)) if txt_p.is_file() else "",
            "text_chars": len(excerpt),
            "vision_packet": True,
        }
        key = (safe_id, int(pg))
        if key in by_key:
            items[by_key[key]] = rec
        else:
            by_key[key] = len(items)
            items.append(rec)
        added.append(rec)

    manifest = {
        "schema": "datasheet-refs-v1",
        "task_id": safe_tid,
        "refs": sorted(items, key=lambda x: (str(x.get("doc_id") or ""), int(x.get("page") or 0))),
    }
    manifest_p.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return {
        "ok": not errors and bool(added),
        "task_id": safe_tid,
        "manifest": str(manifest_p.relative_to(ws)),
        "added": len(added),
        "items": added,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Extract datasheet PDF pages as per-task PNG + text packets")
    ap.add_argument("workspace_dir")
    ap.add_argument("--task", required=True, help="Task ID (e.g. p4_mcu)")
    ap.add_argument("--pdf", required=True, help="Workspace-relative or absolute PDF path")
    ap.add_argument("--pages", required=True, help="Comma-separated 1-indexed page numbers (e.g. 36,37)")
    ap.add_argument("--id", dest="doc_id", default="", help="Short doc identifier")
    ap.add_argument("--figure", default="", help="Human label (e.g. 'Typical Application Schematic')")
    ap.add_argument("--dpi", type=int, default=150)
    args = ap.parse_args(argv)
    pages = [int(x.strip()) for x in args.pages.split(",") if x.strip()]
    res = extract_refs(args.workspace_dir, args.task, args.pdf, pages, doc_id=args.doc_id, figure=args.figure, dpi=args.dpi)
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
