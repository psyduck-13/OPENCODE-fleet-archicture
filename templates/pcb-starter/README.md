# `templates/pcb-starter` — Reusable Starter Template

Do **not** work directly inside this folder. Copy it for each new PCB project:

```bash
cp -r templates/pcb-starter workspaces/<my-new-pcb>
```

## Quick Start
1. Drop all downloaded manufacturer PDFs & errata into `<my-new-pcb>/reference/datasheets/` (and any vendor `.kicad_sym` / `.kicad_mod` / `.step` into `reference/kicad-libs/`).
2. Fill in the `[PLACEHOLDER]` fields in `<my-new-pcb>/PROMPT.md`.
3. Follow `<my-new-pcb>/PCB_ORCHESTRATOR_HANDBOOK.md` from `fleet-plan` (schematics only) → `fleet-execute` → safe delta revisions (`fleet_update_plan` / `Rev:` restore) → separate `.fleet/pcb_plan.json` layout, routing, DRC, renders & Gerber export.
