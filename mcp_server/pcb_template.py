"""Default PCB Design Automation blueprint & plan quality hints for OpenCode Fleet v2.

Used by:
  - `mcp_server/replanner.py` when replanning failed `pcb` tasks (prevents repeating
    monolithic raw `.kicad_sch` truncation loops by guiding the replanner toward
    small Python builder scripts + DigiKey/KiCad library acquisition + kicad-cli ERC).
  - `mcp_server/server.py` (`fleet_save_plan`) to attach actionable PCB workflow
    advisories when a saved PCB plan misses key stages or asks for raw S-expressions.
"""
from __future__ import annotations

import re
from typing import Any

PCB_REPLAN_GUIDANCE = """
PCB DESIGN AUTOMATION RULES (MUST FOLLOW WHEN REPLANNING PCB / SCHEMATIC TASKS):
1. NEVER ask a worker to hand-type a huge 15-30 KB raw `.kicad_sch` S-expression in one turn —
   that causes truncation (`Missing target file blocks`) and syntax errors (`Failed to load schematic`).
2. Fetch PDFs for EVERY `U*` and `Y*` IC/module, extract per-IC specs into `docs/ic_specs/<ref>_<mpn>.json`
   (all 10 mandatory sections: power_on_sequencing, operating_modes, logical_digital, analog_reference,
   oscillator_clock, resistor_networks, capacitors, filters_emc_protection, peripherals, validation_layout —
   with exact page/table citations and `source: "pdf_cited" | "inferred" | "missing_pdf"`), run an independent
   second-pass check, then run `scripts/reconcile_ic_specs.py` to produce `docs/datasheet_checklist.json` (`v2`)
   locking rail voltage windows, strap polarities (`high`/`low`), mode-pin ties, formulas, and `required_spec_ids[]`.
3. Every `required_spec_id` MUST appear in at least one task's `spec_ids` / `components_spec` / `connections_spec`
   (100% Spec -> Task traceability verified by `plan_analyzer.py`).
4. Expand every passive (`C*`, `R*`, `L*`, `FB*`, `D*`) to its own real row & unique ref via a deterministic
   Python script (`scripts/expand_passives.py`) — NEVER cram passives into a BOM text column or dump raw
   multi-KB CSVs inline from an LLM.
5. Instantiate REAL `.kicad_sym` symbols (installed KiCad libs, `Espressif.kicad_sym`, vendor libs) —
   NEVER draw synthetic `Custom:*` boxes with sequential `1..N` pins. Assert `len(placed_pins) == len(real_symbol_pins)`.
6. Keep 1 primary deliverable per subtask (do NOT bundle both a schematic AND a separate audit script
   into the same worker turn — split them into sequential subtasks `a -> b`).
7. Every schematic builder (`scripts/gen_sch_<section>.py`) MUST verify with `kicad-cli sch export netlist`.
   Phase 5 MUST run `kicad-cli sch erc --severity-error --exit-code-violations`, XML netlist export, and
   `verify_datasheet_compliance.py` (`v2`: voltages, strap polarities, mode ties, dividers, crystal caps, RC delays, coupled rules).
""".strip()

CAD_BLENDER_REPLAN_GUIDANCE = """
CAD & BLENDER 3D AUTOMATION RULES (MUST FOLLOW WHEN REPLANNING CAD / BLENDER TASKS):
1. Expose all key dimensions, wall thicknesses, clearances, and hole pitches as top-level parametric variables.
2. For FreeCAD / CadQuery / build123d: use explicit CSG booleans (`fuse`/`cut`), call `doc.recompute()`,
   validate `shape.isValid()` & `Volume > 0` headlessly (`freecadcmd`) before exporting `.STEP` / `.STL`.
3. For Blender (`bpy`): use non-destructive modifier stacks / Geometry Nodes, apply transforms
   (`transform_apply(scale=True)`), and verify headlessly (`blender --background --python script.py`) before live MCP apply.
4. Keep 1 physical part or assembly script per subtask so parallel endpoints never collide on the same viewport.
""".strip()

CODING_REPLAN_GUIDANCE = """
CODING & ARCHITECTURE AUTOMATION RULES (MUST FOLLOW WHEN REPLANNING CODING TASKS):
1. Split into strict 1-file-per-subtask deliverables (separate implementation module from its unit/E2E test file).
2. Freeze exact public function/class signatures in each subtask's `instruction` and keep `context_files` small.
3. Require a concrete behavioral `verify_cmd` (`unittest` / `pytest` / `npm test` / Playwright E2E / MCP stdio handshake).
4. Enforce atomic file writes, path-traversal guards, explicit timeouts, and zero hardcoded secrets.
""".strip()


def is_pcb_task(task: dict[str, Any]) -> bool:
    role = str(task.get("role") or "").strip().lower()
    if role == "pcb":
        return True
    blob = " ".join(
        [
            str(task.get("title") or ""),
            str(task.get("instruction") or ""),
            " ".join(str(x) for x in (task.get("target_files") or [])),
            " ".join(str(x) for x in (task.get("skills_needed") or [])),
        ]
    ).lower()
    return bool(re.search(r"\b(?:kicad|schematic|pcb|erc|drc)\b", blob) or ".kicad_sch" in blob or ".kicad_pcb" in blob)


def is_cad_blender_task(task: dict[str, Any]) -> bool:
    role = str(task.get("role") or "").strip().lower()
    if role in ("cad", "graphics"):
        return True
    blob = " ".join(
        [
            str(task.get("title") or ""),
            str(task.get("instruction") or ""),
            " ".join(str(x) for x in (task.get("target_files") or [])),
            " ".join(str(x) for x in (task.get("skills_needed") or [])),
        ]
    ).lower()
    return any(tok in blob for tok in ("freecad", "blender", "bpy", "cadquery", "build123d", ".step", ".stl", ".blend", ".fcstd"))


def domain_replan_guidance(task: dict[str, Any]) -> str:
    if is_pcb_task(task):
        return PCB_REPLAN_GUIDANCE
    if is_cad_blender_task(task):
        return CAD_BLENDER_REPLAN_GUIDANCE
    return CODING_REPLAN_GUIDANCE


def audit_pcb_plan(tasks: list[dict[str, Any]]) -> list[str]:
    """Return non-blocking quality advisories for PCB plans so Fleet-Plan & users
    catch raw S-expression traps before execution starts.
    """
    pcb_tasks = [t for t in tasks if is_pcb_task(t)]
    if not pcb_tasks:
        return []

    warnings: list[str] = []
    raw_sch_tasks: list[str] = []
    multi_target_tasks: list[str] = []
    for t in pcb_tasks:
        tid = str(t.get("id") or "task")
        targets = [str(x) for x in (t.get("target_files") or [])]
        has_sch = any(x.lower().endswith(".kicad_sch") for x in targets)
        has_py = any(x.lower().endswith(".py") for x in targets)
        if has_sch and not has_py:
            raw_sch_tasks.append(tid)
        if len(targets) > 2:
            multi_target_tasks.append(tid)

    if raw_sch_tasks:
        warnings.append(
            f"Tasks {', '.join(raw_sch_tasks[:6])} target raw `.kicad_sch` directly without a Python builder script — "
            "consider generating schematics via `scripts/gen_sch_<section>.py` + `kicad-cli sch export netlist` to avoid truncation."
        )
    if multi_target_tasks:
        warnings.append(
            f"Tasks {', '.join(multi_target_tasks[:6])} have >2 target files — splitting to 1 target file/script per task improves parallel distribution."
        )
    return warnings
