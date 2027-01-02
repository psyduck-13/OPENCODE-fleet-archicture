---
name: cad-blender
description: End-to-end MCP-deliverable Parametric CAD (FreeCAD / CadQuery / build123d) & Blender 3D (bpy / Geometry Nodes) workflow for OpenCode Fleet v2 — parametric top-level dimensions, explicit CSG booleans, non-destructive modifier stacks, transform hygiene, headless manifold/geometry verification, and live FreeCAD/Blender MCP assembly & renders.
---

# CAD (FreeCAD / CadQuery / build123d) & Blender 3D Skill (Fleet v2 + MCP)

Use this skill for enclosures, mechanical parts, mounting brackets, drone frames, PCB-to-case co-design, 3D assemblies, and Blender renders. Read `references/cad_blender_rules.md` for copy-ready script templates and headless validation commands.

---

## Golden Rules (Deterministic, Parametric & Watertight)
1. **Parametric First (Top-Level Variables):** Every CAD script MUST expose all key dimensions, clearances, wall thicknesses, and hole patterns as named constants at the top of the file (never magic numbers buried in transforms).
2. **1 Component / Sub-Assembly Script per Worker Task:** Split complex mechanical systems (e.g., `bottom_shell.py`, `top_lid.py`, `mounting_posts.py`, `assembly_render.py`) into parallel worker tasks so local ZeroTier nodes (`echo_point`, `StrixHalo`) build parts concurrently, then run a sequential MCP apply/assembly step.
3. **FreeCAD / CadQuery / build123d Hygiene:**
   - Initialize cleanly (`doc = FreeCAD.newDocument("Part")`), prefer constructive solid geometry (`Part.makeBox`, `Part.makeCylinder`, `Part.makeFillet`) or constrained `Sketcher` profiles, perform explicit boolean ops (`fuse`, `cut`, `common`), and ALWAYS call `doc.recompute()`.
   - Run headless geometry & solidity verification (`shape.isValid()`, `shape.isClosed()`, volume > 0, bounding-box dimensions within tolerance) **before** exporting `.FCStd`, `.STEP`, or `.STL`.
4. **Blender (`bpy`) & Geometry Nodes Hygiene:**
   - Prefer **non-destructive modifier stacks** (`MIRROR`, `ARRAY`, `SOLIDIFY`, `BEVEL`, `BOOLEAN`) and Geometry Nodes over destructive raw mesh edits.
   - Apply transforms cleanly (`bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)`) before modifiers, physics, or exports.
   - Verify every script headlessly first (`blender --background --python scripts/<part>.py`) before applying to a live Blender MCP viewport (`:9876`).

---

## Default 5-Phase MCP-Deliverable CAD & 3D Template

### Phase 1 — Mechanical Envelope & Tolerance Spec *(Parallel: `research` + `math`)*
- Extract exact mounting hole patterns, board dimensions, connector cutouts, and thermal clearances (from KiCad `.STEP`/board outline or spec) → `docs/mechanical_spec.json` & `docs/tolerance_budget.md` (3D-print clearance +0.2–0.4 mm, fastener bosses, M2/M3 heat-set insert diameters).

### Phase 2 — Parametric Component Scripts *(Parallel per part: `cad` / `coding`)*
- Each physical part is its own task writing a standalone parametric script (`scripts/cad_<part>.py` using FreeCAD `Part`/`Sketcher`, `CadQuery`, or `build123d`):
  - Exposes top-level parameter block.
  - Builds solid, calls `doc.recompute()`, validates `isValid()` / `isClosed()` / volume / bounding box, and exports `cad/<part>.step` + `cad/<part>.stl`.
  - `verify_cmd`: headless FreeCADCmd / Python execution checking exit code 0, non-empty `.STEP`/`.STL`, and bounding-box assertions.

### Phase 3 — Mesh & Geometry Validation Gate *(Parallel: `analyzer` / `coding`)*
- `scripts/verify_geometry.py`: checks manifold/watertightness (zero non-manifold edges, positive volume, no self-intersections, expected outer dimensions, clearance against PCB `.STEP` keep-outs).

### Phase 4 — Virtual Assembly & Procedural Blender Scene *(Sequential via FreeCAD / Blender MCP: `graphics` / `cad`)*
- Import exported `.STEP`/`.STL` parts + PCB `.STEP` into FreeCAD or Blender (`scripts/blender_assemble.py`).
- Apply non-destructive modifiers, clean PBR materials, camera rig, and 3-point studio lighting; apply scale (`transform_apply(scale=True)`).
- Save `renders/assembly.blend` + `renders/assembly.glb` and verify via `blender --background --python scripts/blender_assemble.py`.

### Phase 5 — Multi-Angle Render & Visual Fit Verification *(Sequential via Blender MCP: `graphics` / `analyzer`)*
- Render orthographic + isometric views (`renders/iso.png`, `renders/top.png`, `renders/section.png`) confirming connector cutouts, standoffs, and clearances visually.
