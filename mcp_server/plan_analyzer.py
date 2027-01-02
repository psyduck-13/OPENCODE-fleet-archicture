"""Planning Analysis Mode — compares a problem statement & draft `.fleet/plan.json`
against the Live Capability Manifest & per-skill `CAPABILITIES.json` rules.

Produces:
  1. Instant deterministic feasibility & anti-pattern audit (0 tokens).
  2. Optional LLM refinement pass that splits oversized tasks, simplifies brittle
     instructions/verify_cmds, routes each task to the best capable endpoint, and
     moves truly unsupported/hardware-only items to `manual_requirements`.
  3. Persists `.fleet/PLAN_ANALYSIS.md` so the user has full transparency before run.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any

from mcp_server.capabilities import build_live_capability_manifest, format_capabilities_for_prompt
from mcp_server.executor import MAX_TOTAL_CONTEXT_CHARS, assess_context_truncation
from mcp_server.pcb_template import is_cad_blender_task, is_pcb_task
from mcp_server.planner import PlanStore, detect_required_mcps
from orchestrator.fleet_client import FleetClient

_HARDWARE_UNSUPPORTED_MARKERS = (
    "oscilloscope",
    "logic analyzer",
    "flash firmware to physical",
    "solder the board",
    "smoke test physical",
    "measure with caliper",
    "3d print physical",
)


def _skill_for_task(task: dict[str, Any]) -> str:
    if is_pcb_task(task):
        return "pcb-design"
    if is_cad_blender_task(task):
        return "cad-blender"
    return "coding-architecture"


def audit_verify_cmd_strength(task: dict[str, Any], skill: str) -> list[dict[str, Any]]:
    """Flag weak/syntax-only verify_cmds (test -s only, py_compile only, PCB without kicad-cli)."""
    findings: list[dict[str, Any]] = []
    tid = str(task.get("id") or "task")
    v_cmd = str(task.get("verify_cmd") or "").strip()
    if not v_cmd:
        return findings
    low = v_cmd.lower()
    targets = [str(x).strip().lower() for x in (task.get("target_files") or []) if str(x).strip()]
    has_semantic = any(
        tok in low
        for tok in (
            "python3 -c",
            "python -c",
            "pytest",
            "unittest",
            "kicad-cli",
            "assert ",
            "grep ",
            "node -e",
            "npm test",
            "verify_",
            "check_",
        )
    )
    # 1. File-existence/non-empty-only checks (allow header-only CSV / empty stub false passes)
    clauses = [c.strip() for c in re.split(r"&&|;|\|\|", low) if c.strip()]
    only_existence = bool(clauses) and all(
        re.match(r"^(?:test\s+-[sfed]|\[?\s*-[sfed]\s+|ls\b|stat\b|wc\s+-c)", c)
        for c in clauses
    )
    if only_existence and not has_semantic:
        findings.append({
            "task_id": tid,
            "severity": "high",
            "code": "WEAK_VERIFY_CMD",
            "message": f"verify_cmd only checks file existence/size (`{v_cmd[:80]}`) — add row/section/schema/CLI assertions.",
        })
        return findings

    # 2. Syntax-only checks (py_compile / ast.parse / node --check only — misses missing imports/runtime bugs)
    non_cd_clauses = [c for c in clauses if not re.match(r"^cd\s+", c)]
    only_syntax = bool(non_cd_clauses) and all(
        re.match(r"^(?:(?:python3?|\.venv\S*/python3?)\s+-m\s+py_compile\b|node\s+--check\b|bash\s+-n\b|sh\s+-n\b|test\s+-[sfed]\b)", c)
        for c in non_cd_clauses
    ) and any(
        re.match(r"^(?:(?:python3?|\.venv\S*/python3?)\s+-m\s+py_compile\b|node\s+--check\b|bash\s+-n\b|sh\s+-n\b)", c)
        for c in non_cd_clauses
    )
    if only_syntax:
        is_exec_script = any(
            re.search(r"(?:^|/)(?:verify|check|run|summarize|build|gen)_[^/]*\.py$", t)
            for t in targets
        )
        findings.append({
            "task_id": tid,
            "severity": "high",
            "code": "WEAK_VERIFY_CMD_SYNTAX_ONLY" if is_exec_script else "WEAK_VERIFY_CMD",
            "message": (
                f"verify_cmd is syntax-only (`{v_cmd[:80]}`) on executable script(s) {targets} — "
                "execute or self-test the script so runtime bugs (e.g. TypeError/cwd) cannot pass silently."
                if is_exec_script
                else f"verify_cmd is syntax-only (`{v_cmd[:80]}`) — misses broken imports/runtime bugs; execute or self-test it."
            ),
        })
        return findings

    # 3. PCB schematic builder without kicad-cli netlist/ERC verification
    is_sch_builder = any(
        t.endswith(".kicad_sch") or re.search(r"gen_sch_.*\.py$", t)
        for t in targets
    )
    if skill == "pcb-design" and is_sch_builder and "kicad-cli" not in low:
        findings.append({
            "task_id": tid,
            "severity": "high",
            "code": "WEAK_VERIFY_CMD",
            "message": "PCB schematic task verify_cmd omits `kicad-cli` (export netlist / ERC) — broken sheets could pass silently.",
        })
    return findings


def negative_test_verify_cmd(verify_cmd: str, target_files: list[str], timeout: int = 8) -> dict[str, Any]:
    """Run verify_cmd inside an empty temp dir against stub target files.

    If `verify_cmd` exits 0 on an empty/header-only/pass stub, it cannot catch bad work!
    """
    v_cmd = str(verify_cmd or "").strip()
    if not v_cmd or not target_files:
        return {"checked": False, "weak": False, "reason": ""}
    # Only run safe offline checks (skip commands that install/network/mutate system state)
    low = v_cmd.lower()
    if any(bad in low for bad in ("curl ", "wget ", "pip ", "npm install", "rm -rf", "sudo ")):
        return {"checked": False, "weak": False, "reason": "skipped_unsafe"}
    with tempfile.TemporaryDirectory() as td:
        ws = Path(td)
        for rel in target_files:
            rs = str(rel).strip()
            if not rs or rs.startswith("/") or ".." in Path(rs).parts:
                continue
            fp = ws / rs
            fp.parent.mkdir(parents=True, exist_ok=True)
            ext = fp.suffix.lower()
            if ext == ".csv":
                fp.write_text("col1,col2\n", encoding="utf-8")
            elif ext == ".py":
                fp.write_text("pass\n", encoding="utf-8")
            elif ext == ".json":
                fp.write_text("{}\n", encoding="utf-8")
            else:
                fp.write_text("stub\n", encoding="utf-8")
        try:
            r = subprocess.run(
                ["bash", "-lc", v_cmd],
                cwd=str(ws),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if r.returncode == 0:
                return {
                    "checked": True,
                    "weak": True,
                    "reason": f"verify_cmd PASSED on empty/header-only/pass stub (`{v_cmd[:80]}`)",
                }
            return {"checked": True, "weak": False, "reason": ""}
        except subprocess.TimeoutExpired:
            return {"checked": True, "weak": False, "reason": ""}
        except Exception as exc:
            return {"checked": False, "weak": False, "reason": str(exc)}


def _check_missing_python_imports(instruction: str, workspace: Path | None = None) -> list[str]:
    """Check explicit `import X` / `from X import ...` mentions in instructions via find_spec."""
    found: list[str] = []
    seen: set[str] = set()
    # Match backticked or standalone explicit python import statements
    for m in re.finditer(r"(?:^|[`\s;])(?:from|import)\s+([A-Za-z_][A-Za-z0-9_]*)\b", str(instruction or "")):
        pkg = m.group(1)
        if pkg in seen or pkg.lower() in ("the", "a", "an", "local", "real", "python", "json", "csv", "bom", "docs", "scripts", "this", "that", "here"):
            continue
        seen.add(pkg)
        # Skip obvious project-local helper module names
        if any(tok in pkg.lower() for tok in ("_inputs", "gen_sch", "verify_", "sch", "lib0", "lib1", "lib2", "lib3")):
            continue
        # Skip workspace-local modules in root, scripts/, or src/ (e.g. scripts/kicad_sym_inst.py)
        if workspace is not None and any(
            (base / f"{pkg}.py").is_file() or (base / pkg / "__init__.py").is_file()
            for base in (workspace, workspace / "scripts", workspace / "src")
        ):
            continue
        # Only flag snake_case or lowercase library-style imports explicitly wrapped in `from X import` or `import X`
        if re.search(rf"(?:from\s+{re.escape(pkg)}\s+import|`import\s+{re.escape(pkg)}`)", str(instruction or "")):
            try:
                if importlib.util.find_spec(pkg) is None:
                    found.append(pkg)
            except Exception:
                continue
    return found


def audit_plan_against_capabilities(
    workspace_dir: str | Path,
    plan: dict[str, Any],
    manifest: dict[str, Any] | None = None,
    *,
    client: FleetClient | None = None,
) -> dict[str, Any]:
    """Deterministic zero-token audit comparing every task against live setup capabilities."""
    ws = Path(workspace_dir).resolve()
    cap = manifest or build_live_capability_manifest(client)
    cli_tools = cap.get("cli_tools") or {}
    en_doms = cap.get("enabled_domains") or {}
    ep_by_id = {str(e["id"]).lower(): e for e in (cap.get("endpoints") or [])}
    agentic_ids = [str(e["id"]) for e in (cap.get("endpoints") or []) if e.get("can_read_disk")]
    direct_ids = [str(e["id"]) for e in (cap.get("endpoints") or []) if not e.get("can_read_disk")]

    findings: list[dict[str, Any]] = []
    manual_requirements: list[dict[str, str]] = []
    recommended_routes: dict[str, str] = {}

    all_targets_produced: set[str] = set()
    for _t in plan.get("tasks") or []:
        for _tf in _t.get("target_files") or []:
            if str(_tf).strip():
                all_targets_produced.add(str(_tf).strip())

    for t in plan.get("tasks") or []:
        tid = str(t.get("id") or "task")
        skill = _skill_for_task(t)
        targets = [str(x) for x in (t.get("target_files") or []) if str(x).strip()]
        contexts = [str(x) for x in (t.get("context_files") or []) if str(x).strip()]
        v_cmd = str(t.get("verify_cmd") or "").strip()
        instr_low = f"{t.get('title', '')} {t.get('instruction', '')}".lower()
        cur_ep = str(((t.get("assigned_endpoints") or [""])[0]) or "").strip().lower()
        if cur_ep in ("antigravity", "agy"):
            cur_ep = "agy-cli"
        elif cur_ep == "nvidia":
            cur_ep = "nemotron"

        # 1. Check truly unsupported physical/hardware actions
        for mk in _HARDWARE_UNSUPPORTED_MARKERS:
            if mk in instr_low:
                findings.append({
                    "task_id": tid,
                    "severity": "high",
                    "code": "UNSUPPORTED_CAPABILITY",
                    "message": f"Task references '{mk}', which cannot be executed autonomously without physical hardware.",
                })
                manual_requirements.append({
                    "task_id": tid,
                    "reason": f"Requires physical/manual step: {mk}",
                })
                break

        # 2. Check target count scope (>2 target_files risks timeout/truncation)
        if len(targets) > 2:
            findings.append({
                "task_id": tid,
                "severity": "high",
                "code": "OVERSIZED_TARGETS",
                "message": f"{len(targets)} target_files (>2) — split into sequential <=2-file subtasks.",
            })

        # 3. Check raw schematic / binary CAD anti-patterns
        if skill == "pcb-design":
            has_sch = any(x.lower().endswith(".kicad_sch") for x in targets)
            has_py = any(x.lower().endswith(".py") for x in targets)
            if has_sch and not has_py:
                findings.append({
                    "task_id": tid,
                    "severity": "high",
                    "code": "RAW_KICAD_SCH",
                    "message": "Targets raw .kicad_sch directly without a Python builder script (scripts/gen_sch_<section>.py).",
                })
            if not cli_tools.get("kicad-cli", True) and "kicad-cli" in v_cmd:
                findings.append({
                    "task_id": tid,
                    "severity": "high",
                    "code": "MISSING_CLI_TOOL",
                    "message": "verify_cmd uses kicad-cli, which is not installed/on PATH.",
                })
        # 3b. PCB datasheet-anchored anti-patterns (synthetic boxes, prose passives, PDF on direct-HTTP, missing refs)
        if skill == "pcb-design":
            if re.search(r"(?:synthetic|custom:\*|sequential\s+pin|placeholder\s+box|block[- ]diagram\s+symbol)", instr_low):
                findings.append({
                    "task_id": tid,
                    "severity": "high",
                    "code": "SYNTHETIC_SCHEMATIC_EMITTER",
                    "message": "Instruction references synthetic/Custom:* sequential-pin boxes instead of real .kicad_sym definitions.",
                })
            if any(x.lower().endswith("bom.csv") for x in targets) and re.search(r"(?:passives?\s+column|comma[- ]separated\s+passives)", instr_low):
                findings.append({
                    "task_id": tid,
                    "severity": "medium",
                    "code": "PROSE_ONLY_PASSIVES",
                    "message": "BOM task stores passives as prose in a text column; expand each C*/R*/L* to its own row via scripts/expand_passives.py.",
                })
            needs_pdf_read = bool(
                any(x.lower().endswith(".pdf") for x in contexts)
                or re.search(r"\b(?:datasheet_checklist\.json|read\s+(?:the\s+)?(?:local\s+)?pdf|extract\s+from\s+(?:pdf|datasheet))\b", instr_low)
            )
            if needs_pdf_read and cur_ep and cur_ep in ep_by_id and not ep_by_id[cur_ep].get("can_read_disk"):
                findings.append({
                    "task_id": tid,
                    "severity": "high",
                    "code": "PDF_TASK_ON_DIRECT_HTTP",
                    "message": f"Datasheet/PDF extraction task assigned to direct-HTTP endpoint `{cur_ep}` (cannot run pdftotext/read PDFs); route to agentic CLI.",
                })
            is_sch_task = any(x.lower().endswith(".kicad_sch") or re.search(r"gen_sch_.*\.py$", x.lower()) for x in targets)
            if is_sch_task and not (t.get("datasheet_refs") or (t.get("components_spec") and t.get("connections_spec"))):
                findings.append({
                    "task_id": tid,
                    "severity": "medium",
                    "code": "MISSING_DATASHEET_REFS",
                    "message": "Schematic task lacks datasheet_refs screenshots or detailed components_spec/connections_spec — extract refs via extract_datasheet_refs.py or enrich plan.",
                })
        elif skill == "cad-blender":
            has_bin = any(x.lower().endswith((".fcstd", ".blend", ".step", ".stl")) for x in targets)
            has_py = any(x.lower().endswith(".py") for x in targets)
            if has_bin and not has_py:
                findings.append({
                    "task_id": tid,
                    "severity": "medium",
                    "code": "RAW_CAD_TARGET",
                    "message": "Targets binary CAD/Blender file without a parametric Python script.",
                })

        # 3c. Plan-time check for nonexistent Python imports & missing reference/context files
        for bad_pkg in _check_missing_python_imports(str(t.get("instruction") or ""), workspace=ws):
            findings.append({
                "task_id": tid,
                "severity": "high",
                "code": "UNKNOWN_PYTHON_IMPORT",
                "message": f"Instruction references Python package '{bad_pkg}', which is not installed in this environment.",
            })
        for cf in contexts:
            if cf not in all_targets_produced and not (ws / cf).is_file():
                findings.append({
                    "task_id": tid,
                    "severity": "medium",
                    "code": "MISSING_REFERENCE_FILE",
                    "message": f"context_files entry '{cf}' does not exist on disk and is not produced by any task.",
                })
        for dr in (t.get("datasheet_refs") or []):
            if isinstance(dr, dict):
                dr_file = str(dr.get("png") or dr.get("file") or "").strip()
                if dr_file and not (ws / dr_file).is_file() and dr_file not in all_targets_produced:
                    findings.append({
                        "task_id": tid,
                        "severity": "medium",
                        "code": "MISSING_REFERENCE_FILE",
                        "message": f"datasheet_refs asset '{dr_file}' missing on disk — run extract_datasheet_refs.py or fetch datasheet.",
                    })

        # 4. Missing or weak verify_cmd (regex + stub negative-test)
        if not v_cmd:
            findings.append({
                "task_id": tid,
                "severity": "medium",
                "code": "MISSING_VERIFY_CMD",
                "message": "Task has no runnable verify_cmd; bugs could pass silently.",
            })
        else:
            v_findings = audit_verify_cmd_strength(t, skill)
            findings.extend(v_findings)
            if not v_findings and targets and v_cmd.strip().lower() not in ("true", ":", "exit 0"):
                neg = negative_test_verify_cmd(v_cmd, targets, timeout=5)
                if neg.get("weak"):
                    findings.append({
                        "task_id": tid,
                        "severity": "high",
                        "code": "WEAK_VERIFY_CMD_STUB_PASS",
                        "message": str(neg.get("reason") or "verify_cmd passes on empty/stub target file."),
                    })

        # 5. Required MCP check
        for m in detect_required_mcps(t):
            dom = {"kicad": "pcb", "freecad": "cad", "blender": "blender"}.get(m, m)
            if not en_doms.get(dom, False):
                findings.append({
                    "task_id": tid,
                    "severity": "medium",
                    "code": "MCP_DISABLED",
                    "message": f"Task requires MCP '{m}' (domain '{dom}'), currently toggled OFF in Orchestrator Widget.",
                })

        # 6. Context truncation vs endpoint capability
        ctx_chk = assess_context_truncation(ws, targets, contexts)
        needs_agentic = len(targets) > 2 or bool(ctx_chk.get("truncated")) or len(contexts) > 4
        if needs_agentic:
            if cur_ep and cur_ep in ep_by_id and not ep_by_id[cur_ep].get("can_read_disk"):
                cap_kb = max(1, MAX_TOTAL_CONTEXT_CHARS // 1000)
                findings.append({
                    "task_id": tid,
                    "severity": "high",
                    "code": "ENDPOINT_CAPABILITY_MISMATCH",
                    "message": (
                        f"Assigned to direct-HTTP endpoint `{cur_ep}` (no disk tools, {cap_kb}KB cap), "
                        f"but task has {len(targets)} target_files / {len(contexts)} context_files / truncated={ctx_chk.get('truncated')}."
                    ),
                })
            if agentic_ids:
                recommended_routes[tid] = agentic_ids[0]
        else:
            if cur_ep and cur_ep not in ep_by_id:
                findings.append({
                    "task_id": tid,
                    "severity": "medium",
                    "code": "ENDPOINT_UNAVAILABLE",
                    "message": f"Assigned endpoint `{cur_ep}` is currently offline or disabled.",
                })
            if direct_ids:
                recommended_routes[tid] = direct_ids[0]
            elif agentic_ids:
                recommended_routes[tid] = agentic_ids[0]

    # 7. Multi-sheet PCB plans MUST include a final cross-sheet ERC / netlist acceptance gate
    all_tasks = list(plan.get("tasks") or [])
    sch_tasks = [
        t for t in all_tasks
        if any(
            str(f).lower().endswith(".kicad_sch") or re.search(r"gen_sch_.*\.py$", str(f).lower())
            for f in (t.get("target_files") or [])
        )
    ]
    if len(sch_tasks) >= 2:
        has_ds_checklist = any(
            "datasheet_checklist.json" in " ".join(str(x).lower() for x in (t.get("target_files") or []))
            or "datasheet_checklist" in str(t.get("instruction") or "").lower()
            or "reconcile_ic_specs" in str(t.get("verify_cmd") or "").lower()
            or "reconcile_ic_specs" in str(t.get("instruction") or "").lower()
            for t in all_tasks
        )
        if not has_ds_checklist:
            findings.append({
                "task_id": "plan",
                "severity": "high",
                "code": "MISSING_DATASHEET_CHECKLIST",
                "message": (
                    f"Multi-sheet PCB plan ({len(sch_tasks)} schematic tasks) has no Phase 1 task producing "
                    "`docs/datasheet_checklist.json` (real pin counts, flash, rails, strapping, passives baseline)."
                ),
            })
        has_erc_gate = any(
            "kicad-cli" in str(t.get("verify_cmd") or "").lower()
            and "erc" in str(t.get("verify_cmd") or "").lower()
            for t in all_tasks
        )
        if not has_erc_gate:
            findings.append({
                "task_id": "plan",
                "severity": "high",
                "code": "MISSING_FINAL_ERC_GATE",
                "message": (
                    f"Multi-sheet PCB plan ({len(sch_tasks)} schematic tasks) has no final cross-sheet "
                    "`kicad-cli sch erc` (+ netlist verification) acceptance task."
                ),
            })
        has_reconcile = any(
            "reconcile_ic_specs" in " ".join([
                str(t.get("verify_cmd") or ""),
                str(t.get("instruction") or ""),
                " ".join(str(x) for x in (t.get("target_files") or [])),
            ]).lower()
            for t in all_tasks
        )
        if not has_reconcile and (ws / "docs" / "ic_specs").is_dir():
            findings.append({
                "task_id": "plan",
                "severity": "medium",
                "code": "MISSING_IC_SPEC_RECONCILE",
                "message": (
                    "Workspace has docs/ic_specs/ but plan does not run `reconcile_ic_specs.py` "
                    "to lock v2 rails, strap polarities, math, and required_spec_ids."
                ),
            })
        # Check 100% Spec -> Task traceability when datasheet_checklist.json v2 exists
        ds_chk_path = ws / "docs" / "datasheet_checklist.json"
        if ds_chk_path.is_file():
            try:
                ds_chk = json.loads(ds_chk_path.read_text(encoding="utf-8"))
                req_ids = [str(x) for x in (ds_chk.get("required_spec_ids") or []) if str(x).strip()]
                if req_ids:
                    tasks_blob = json.dumps(all_tasks)
                    uncovered = [sid for sid in req_ids if sid not in tasks_blob]
                    if uncovered:
                        findings.append({
                            "task_id": "plan",
                            "severity": "high",
                            "code": "UNCOVERED_DATASHEET_ITEM",
                            "message": (
                                f"{len(uncovered)}/{len(req_ids)} required datasheet spec_id(s) are NOT assigned to any task: "
                                + ", ".join(uncovered[:8])
                            ),
                        })
            except Exception:
                pass
        # Flag schematic tasks referencing ICs without a matching docs/ic_specs/ packet when ic_specs is used
        ic_specs_dir = ws / "docs" / "ic_specs"
        if ic_specs_dir.is_dir():
            known_ic_refs = set()
            for sf in ic_specs_dir.glob("*.json"):
                try:
                    known_ic_refs.add(str(json.loads(sf.read_text(encoding="utf-8")).get("ref") or "").strip())
                except Exception:
                    pass
            for t in sch_tasks:
                t_blob = " ".join([
                    str(t.get("title") or ""),
                    str(t.get("instruction") or ""),
                    json.dumps(t.get("components_spec") or []),
                ])
                for m_ref in re.findall(r"\bU\d+\b", t_blob):
                    if m_ref not in known_ic_refs:
                        findings.append({
                            "task_id": str(t.get("id") or "task"),
                            "severity": "medium",
                            "code": "MISSING_IC_DATASHEET",
                            "message": f"Task references IC {m_ref} which has no per-IC spec in docs/ic_specs/.",
                        })
                        break

    high_cnt = sum(1 for f in findings if f["severity"] == "high")
    med_cnt = sum(1 for f in findings if f["severity"] == "medium")
    score = max(0, 100 - high_cnt * 18 - med_cnt * 6)
    return {
        "feasibility_score": score,
        "findings": findings,
        "high_count": high_cnt,
        "medium_count": med_cnt,
        "manual_requirements": manual_requirements,
        "recommended_routes": recommended_routes,
        "manifest_summary": {
            "installed_tools": [k for k, v in cli_tools.items() if v],
            "enabled_domains": [k for k, v in en_doms.items() if v],
            "endpoints": [f"{e['id']} ({e['kind']})" for e in (cap.get("endpoints") or [])],
        },
    }


def write_plan_analysis_md(workspace_dir: str | Path, report: dict[str, Any]) -> Path:
    ws = Path(workspace_dir).resolve()
    out = ws / ".fleet" / "PLAN_ANALYSIS.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time()))
    lines = [
        "# Fleet Planning Analysis Report",
        "",
        f"- **Generated:** {ts}",
        f"- **Feasibility Score:** {report.get('feasibility_score', 100)} / 100",
        f"- **Findings:** {report.get('high_count', 0)} high · {report.get('medium_count', 0)} medium",
    ]
    if report.get("analyzed_by"):
        lines.append(f"- **Analyzed By:** `{report['analyzed_by']}`")
    if report.get("llm_summary"):
        lines.extend(["", "## AI Capability & Refinement Summary", str(report["llm_summary"])])

    ms = report.get("manifest_summary") or {}
    lines.extend([
        "",
        "## Live Setup Snapshot",
        f"- **Installed CLI Tools:** {', '.join(ms.get('installed_tools') or []) or 'none'}",
        f"- **Enabled MCP Domains:** {', '.join(ms.get('enabled_domains') or []) or 'coding only'}",
        f"- **Available Endpoints:** {', '.join(ms.get('endpoints') or []) or 'none'}",
        "",
        "## Pre-Flight Findings",
    ])
    findings = list(report.get("findings") or [])
    if not findings:
        lines.append("- ✅ No capability gaps or anti-patterns detected — plan is ready to run!")
    else:
        for f in findings:
            lines.append(f"- **[{str(f.get('severity', 'med')).upper()}] `{f.get('task_id')}` ({f.get('code')}):** {f.get('message')}")

    manuals = list(report.get("manual_requirements") or [])
    if manuals:
        lines.extend(["", "## Manual / Unsupported Items (Not Auto-Runnable)"])
        for m in manuals:
            lines.append(f"- `{m.get('task_id')}`: {m.get('reason')}")

    routes = report.get("recommended_routes") or {}
    if routes:
        lines.extend(["", "## Recommended Endpoint Routing"])
        for tid, ep in routes.items():
            lines.append(f"- `{tid}` → `{ep}`")

    splits = list(report.get("tasks_to_split") or [])
    if splits:
        lines.extend(["", "## Suggested Task Splits (Manual or Replan)"])
        for s in splits:
            lines.append(f"- `{s.get('task_id')}`: {s.get('reason')}")

    if report.get("refined_applied"):
        lines.extend(["", "## Refinements Applied", str(report.get("refined_note") or "Refined plan saved to `.fleet/plan.json`.")])

    from orchestrator.state import atomic_write_text
    atomic_write_text(out, "\n".join(lines) + "\n")
    return out


def analyze_and_refine_plan(
    workspace_dir: str | Path,
    *,
    client: FleetClient | None = None,
    endpoint_id: str = "auto",
    model_override: str = "",
    use_llm: bool = True,
    auto_apply_refinements: bool = False,
    invoke_fn=None,
) -> dict[str, Any]:
    """Full Planning Analysis Mode: deterministic audit + optional LLM refinement pass."""
    ws = Path(workspace_dir).resolve()
    ps = PlanStore(ws)
    plan = ps.load_plan()
    if not plan:
        raise FileNotFoundError(f"No active plan found at {ps.plan_path}")

    fc = client or FleetClient()
    manifest = build_live_capability_manifest(fc)
    audit = audit_plan_against_capabilities(ws, plan, manifest, client=fc)
    audit["refined_applied"] = False
    audit["refined_note"] = ""

    if use_llm and (audit["findings"] or auto_apply_refinements):
        from mcp_server.replanner import _invoke_replan_endpoint, pick_best_replan_endpoint

        chosen_ep = pick_best_replan_endpoint(endpoint_id, failed_ep_key="", client=fc)
        sys_msg = (
            "You are a Fleet Planning Analyst comparing a draft execution plan against the live setup's "
            "Capability Manifest. Return ONLY valid JSON:\n"
            "{\n"
            '  "summary": "2-4 sentences evaluating feasibility and the highest-value improvements",\n'
            '  "manual_requirements": [{"task_id": "tX", "reason": "Why it requires human/hardware"}],\n'
            '  "route_overrides": {"t1": "openai", "t2": "deepseek"},\n'
            '  "tasks_to_split": [{"task_id": "t5", "reason": "Why it should be split into smaller subtasks"}]\n'
            "}"
        )
        compact_tasks = [
            {
                "id": t.get("id"),
                "title": t.get("title"),
                "role": t.get("role"),
                "target_files": t.get("target_files") or [],
                "context_files": t.get("context_files") or [],
                "assigned_endpoints": t.get("assigned_endpoints") or [],
                "verify_cmd": str(t.get("verify_cmd") or "")[:180],
                "depends_on": t.get("depends_on") or [],
            }
            for t in (plan.get("tasks") or [])
        ]
        user_msg = (
            f"PROBLEM STATEMENT:\nTitle: {plan.get('title', '')}\nSummary: {plan.get('summary', '')}\n\n"
            f"{format_capabilities_for_prompt(manifest)}\n\n"
            f"DETERMINISTIC AUDIT FINDINGS:\n{json.dumps(audit['findings'], indent=2)}\n\n"
            f"PLAN TASKS:\n{json.dumps(compact_tasks, indent=2)}"
        )
        try:
            if invoke_fn is not None:
                raw, mdl = invoke_fn(chosen_ep, sys_msg, user_msg, ws, fc)
            else:
                raw, mdl = _invoke_replan_endpoint(
                    chosen_ep, sys_msg, user_msg, ws, fc, model_override=model_override
                )
            text = re.sub(r"<think>.*?</think>", "", str(raw or ""), flags=re.DOTALL | re.IGNORECASE).strip()
            m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
            cands = [m.group(1)] if m else []
            fb, lb = text.find("{"), text.rfind("}")
            if fb >= 0 and lb > fb:
                cands.append(text[fb:lb + 1])
            parsed: dict[str, Any] | None = None
            for c in cands:
                try:
                    obj = json.loads(c)
                    if isinstance(obj, dict):
                        parsed = obj
                        break
                except Exception:
                    continue
            if parsed:
                audit["analyzed_by"] = f"{chosen_ep}:{mdl}".strip(":")
                audit["llm_summary"] = str(parsed.get("summary") or "").strip()
                if isinstance(parsed.get("manual_requirements"), list):
                    existing_m = {(x.get("task_id"), x.get("reason")) for x in audit["manual_requirements"]}
                    for x in parsed["manual_requirements"]:
                        if isinstance(x, dict) and x.get("task_id") and (x.get("task_id"), x.get("reason")) not in existing_m:
                            audit["manual_requirements"].append({
                                "task_id": str(x["task_id"]),
                                "reason": str(x.get("reason") or "Manual step required"),
                            })
                if isinstance(parsed.get("route_overrides"), dict):
                    for tid, ep in parsed["route_overrides"].items():
                        if ep:
                            audit["recommended_routes"][str(tid)] = str(ep).strip()
                audit["tasks_to_split"] = list(parsed.get("tasks_to_split") or [])
        except Exception as exc:
            audit["llm_error"] = str(exc)[:200]

    if auto_apply_refinements and audit.get("recommended_routes"):
        applied_r = []
        valid_eps = {str(e["id"]).lower() for e in (manifest.get("endpoints") or [])}
        fresh = ps.load_plan()
        for t in fresh.get("tasks") or []:
            tid = str(t.get("id") or "")
            if str(t.get("status") or "").lower() == "passed":
                continue
            rec_ep = str(audit["recommended_routes"].get(tid) or "").strip()
            if rec_ep and rec_ep.lower() in valid_eps and not (t.get("assigned_endpoints") or []):
                ps.set_task_assignment(tid, rec_ep)
                applied_r.append(f"{tid}->{rec_ep}")
        if applied_r:
            audit["refined_applied"] = True
            audit["refined_note"] = f"Auto-assigned {len(applied_r)} unassigned task(s): {', '.join(applied_r)}"

    md_path = write_plan_analysis_md(ws, audit)
    audit["report_path"] = str(md_path)
    return audit
