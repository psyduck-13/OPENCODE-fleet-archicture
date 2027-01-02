# CAD (FreeCAD / CadQuery / build123d) & Blender (`bpy`) Reference Rules

## 1. FreeCAD Parametric Python Template
```python
import FreeCAD, Part, Mesh

# === TOP-LEVEL PARAMETRIC DIMENSIONS (mm) ===
LENGTH = 44.0
WIDTH = 44.0
HEIGHT = 12.0
WALL = 2.0
HOLE_PITCH = 30.5
HOLE_DIA = 3.2

doc = FreeCAD.newDocument("EnclosureBase")
outer = Part.makeBox(LENGTH, WIDTH, HEIGHT)
inner = Part.makeBox(LENGTH - 2 * WALL, WIDTH - 2 * WALL, HEIGHT - WALL, FreeCAD.Vector(WALL, WALL, WALL))
shell = outer.cut(inner)

# Mounting holes
cx, cy = LENGTH / 2.0, WIDTH / 2.0
for dx in (-HOLE_PITCH / 2.0, HOLE_PITCH / 2.0):
    for dy in (-HOLE_PITCH / 2.0, HOLE_PITCH / 2.0):
        hole = Part.makeCylinder(HOLE_DIA / 2.0, HEIGHT + 2.0, FreeCAD.Vector(cx + dx, cy + dy, -1.0))
        shell = shell.cut(hole)

assert shell.isValid() and shell.Volume > 0, "Invalid solid geometry!"
obj = doc.addObject("Part::Feature", "BaseShell")
obj.Shape = shell
doc.recompute()
shell.exportStep("cad/base_shell.step")
Mesh.export([obj], "cad/base_shell.stl")
```
- **Headless verification command:** `freecadcmd scripts/cad_base_shell.py && test -s cad/base_shell.step && test -s cad/base_shell.stl`

## 2. CadQuery / build123d Best Practices
- Always keep parameters in a top-level `PARAMS = {...}` dict or dataclass so parts can be batch-regenerated for tolerance sweeps.
- Validate solid count (`len(result.solids().vals()) == 1`) and bounding box (`bb.xlen`, `bb.ylen`, `bb.zlen`) before calling `.export(..., "part.step")`.

## 3. Blender (`bpy`) & Geometry Nodes Template
```python
import bpy

# Clean scene safely
bpy.ops.object.select_all(action="SELECT")
bpy.ops.object.delete(use_global=False)

# Create parametric base mesh & apply scale before modifiers
bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, 0.0, 0.0))
obj = bpy.context.active_object
obj.name = "ParametricHousing"
obj.scale = (0.044, 0.044, 0.012)
bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)

# Non-destructive modifier stack
solid = obj.modifiers.new(name="Solidify", type="SOLIDIFY")
solid.thickness = 0.002
bevel = obj.modifiers.new(name="Bevel", type="BEVEL")
bevel.width = 0.001
bevel.segments = 3

bpy.ops.wm.save_as_mainfile(filepath="renders/assembly.blend")
```
- **Headless verification command:** `blender --background --python scripts/blender_assemble.py -- --verify`
- **Geometry Nodes:** Attach a `NODES` modifier (`obj.modifiers.new("GeoNodes", "NODES")`) for repeatable procedural arrays, cooling vents, and honeycomb cutouts so parameters stay non-destructive.
- **MCP Rule:** Never mutate the same live Blender (`:9876`) or FreeCAD (`:9875`) viewport concurrently from parallel workers — generate scripts in parallel, apply sequentially.
