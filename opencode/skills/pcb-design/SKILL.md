---
name: pcb-design
description: End-to-end MCP-deliverable PCB & Schematic Design workflow for OpenCode Fleet v2 — read-only audit, ASCII power-tree planning, open-source reference search, DigiKey/Mouser/LCSC BOM & library acquisition, modular Python schematic builders + KiCad MCP, connectivity hygiene, closed-loop ERC/DRC + baseline netlist diffing, and JLCPCB fabrication export.
---

# PCB / KiCad / Electronics Engineering Skill (Fleet v2 + KiCad MCP)

Use this skill for all schematics, PCBs, flight controllers, ESCs, power boards, and hardware designs. Read `references/pdn_highspeed_battery.md` whenever working on high-current PDN, differential/RF routing, or battery/power management, and read **`references/mcu_layout_playbook.md`** for the mandatory **6-step MCU placement & routing order**.

---

## Golden Rules (Read-Only First & Zero Hallucinated Footprints)
1. **Read-Only First Policy:** Never modify existing `.kicad_sch` or `.kicad_pcb` files blindly. Always inspect existing project files, nets, BOM, and baseline netlist first (`kicad-cli sch export netlist`).
2. **ASCII Power-Tree & Bus Plan Before Wiring:** Sketch the complete power tree (`VBAT -> TVS/eFuse -> Buck -> LDOs -> MCU/Sensors`) and bus topology (SPI/I2C/UART/USB/DShot) in `docs/power_budget.md` & `docs/interface.md` before generating any schematic sheet.
3. **NEVER hand-type raw 15–30 KB `.kicad_sch` S-expressions in one worker turn.**
   - Every schematic section task MUST create a **compact, deterministic Python builder script** (`scripts/gen_sch_<section>.py`, 100–250 lines) that reads `bom/BOM.csv` + `docs/pinmap.csv` + `libs/` (or calls **KiCad MCP**) and verifies with:
     `python3 scripts/gen_sch_<section>.py && kicad-cli sch export netlist <sheet>.kicad_sch -o /tmp/<sheet>.net`
   - Keep **1 primary file/script per task** so local ZeroTier nodes (`echo_point`, `StrixHalo`) and cloud endpoints complete in parallel without truncation.
4. **Real Manufacturer Symbols, Footprints & 3D Models Only (NO Synthetic `Custom:*` Boxes):**
   - Check installed KiCad standard libraries first (`/usr/share/kicad/symbols`, `/usr/share/kicad/footprints`) and local vendor libs (e.g. `Espressif.kicad_sym`).
   - Always fetch missing parts from **DigiKey / Mouser / LCSC / SnapEDA / UltraLibrarian / `easyeda2kicad` / KiCad GitLab** into `libs/<project>.kicad_sym` and `libs/<project>.pretty/`. **Never fabricate synthetic sequential-pin `1..N` box symbols or 2–5 pad placeholder blocks.**
   - Every `gen_sch_<section>.py` MUST assert `len(placed_pins) == len(real_symbol_pins)` (including EP/shield pins and explicit `no_connect` markers).
5. **Per-IC Specs & Machine-Readable Datasheet Checklist (`v2`):**
   - Fetch PDFs for **every `U*` and `Y*` IC/module** in `reference/datasheets/`. Extract per-IC specs into `docs/ic_specs/<ref>_<mpn>.json` (all 10 mandatory sections, `power_pins[]`, `strapping_pins[]` with **`target_level: "high"|"low"`**, `mode_pins[]`, `dividers[]`, `crystal_calcs[]`, `rc_delays[]`, `led_limits[]`, `coupled_requirements[]`, exact page citations, and `source: "pdf_cited" | "inferred" | "missing_pdf"`) using an **agentic disk-read endpoint** (never direct-HTTP workers).
   - Run **`scripts/reconcile_ic_specs.py`** to deterministically check missing rails, strap conflicts, and formulas, emitting **`docs/datasheet_checklist.json` (`v2`)** + `required_spec_ids[]` for 100% Spec → Task → Netlist traceability.
   - If a local datasheet is outdated or missing, **tag `source: "missing_pdf"` and raise `MISSING_REFERENCE` via `===ISSUE===`** instead of guessing.
6. **Ref-per-Passive BOM & Schematic Connectivity Hygiene (Every Sheet):**
   - **Never cram passives into a text column** (`"10uF + 100nF x8"`). Give every placed capacitor, resistor, inductor, ferrite, diode, and TVS its own unique ref row (`C1`, `R1`, `L1`, …) via a deterministic Python script (`scripts/expand_passives.py`) instead of huge inline LLM CSV dumps.
   - No orphaned mid-span wire taps or floating pins (explicit `no_connect` only on verified unused pins).
   - Mandatory pull-ups on every `I2C*` (`SDA`/`SCL`) and `SDMMC*` (`CMD`, `D0–D3`) net, `5.1 kΩ Rd` on USB-C `CC1`/`CC2`, divider on `VBUS_DET`, **ideal-diode / power-MUX OR-ing (e.g. `TPS2116`) or wide-VIN buck (`≤3.5 V` min `VIN`)** on dual power inputs, exact **`VDD_HP` core voltage (`+1V1`)**, **Ethernet MagJack `TCT`/`RCT` tied to `+3V3` (via ferrite bead)**, exact **MCU boot-strap pin (`C5_BOOT` → `GPIO28`)**, `NRST`/`BOOT0`/strapping resistors, and `PWR_FLAG` only on undriven source rails.
   - **Readable schematic drawing standard:** Use genuine KiCad **`power:GND`, `power:+3V3`, `power:+5V`, `power:+1V8`, `power:+1V1`, `power:+2V8`** symbols and **drawn point-to-point Manhattan wires** between intra-sheet components — reserve `global_label`s for cross-sheet signals only (avoid floating label islands).
   - Verify regulator feedback resistor divider math (`Vout = Vref * (1 + R1/R2)`) and every datasheet decoupling cap (`VDD`, `VDDA`, `VBAT`, `VCAP`, `VDDCR`).

---

## Default 6-Phase MCP-Deliverable PCB Template

### Phase 1 — Open-Source Reference, Datasheet Checklist & Electrical Math *(Parallel: `research` + `math`)*
- **`p1_ref_search` (`research`, agentic endpoint)**: Search GitHub / Betaflight / ArduPilot / AM32 / vendor eval boards for similar open-source KiCad projects, pinouts, component baselines, and known errata → `docs/reference_audit.md`.
- **`p1_datasheet_checklist` (`research`, agentic endpoint)**: Read local PDFs in `reference/datasheets/` via `pdftotext` and freeze `docs/datasheet_checklist.json` (schema: `references/datasheet_checklist_schema.md`) capturing exact packages, `min_pins`, `requires_external_flash`, rail voltages, strapping pins, USB-C `CC1`/`CC2`, and baseline passive counts.
- **`p1_power_math` (`math`)**: Draw ASCII power-tree + compute input envelope, peak/continuous currents, buck/LDO dropout & thermal dissipation, feedback divider values, decoupling counts, and trace-width/copper-weight sizing → `docs/power_budget.md` (apply `references/pdn_highspeed_battery.md`).

### Phase 2 — Requirements, Active BOM, Passive Expansion & Pinmap Freeze *(Parallel: `research` + `pcb`)*
- **`p2_bom_actives` (`research`)**: Create active IC/connector/flash/protection BOM rows cross-referenced against **DigiKey / Mouser / LCSC** (exact MPN, SKU/LCSC `Cxxxxx`, real KiCad symbol & footprint IDs, datasheet rev).
- **`p2_bom_passives` (`coding`, Python script)**: Run `scripts/expand_passives.py` driven by `docs/datasheet_checklist.json` to emit **one real row & ref per passive** (`C*`, `R*`, `L*`, `FB*`, `D*`, `Q*`) into `bom/BOM.csv` — never inline huge CSV tables in LLM output.
- **`p2_pinmap` (`pcb`)**: Freeze MCU pin allocation using **real package pin numbers** (AF, timers, DMA, SPI/I2C/UART/ADC/SWD/USB/DShot) and inter-board connector pinouts → `docs/pinmap.csv` and `docs/interface.md`.

### Phase 3 — Symbol, Footprint & 3D Library Acquisition *(Parallel per subsystem: `pcb` / `coding`)*
- Split into parallel subsystem tasks (`p3_lib_mcu`, `p3_lib_power`, `p3_lib_sensors`, `p3_lib_connectors`):
  - Check local KiCad libs → fetch missing symbols, footprints, and STEP 3D models from DigiKey/LCSC/`easyeda2kicad` into `libs/`.
  - Gate check: `scripts/verify_libs.py` verifies every BOM MPN has a valid symbol + footprint with exact datasheet pin count.

### Phase 4 — Modular Schematic Sections *(Parallel per section: `pcb` + `coding`)*
- 1 compact `scripts/gen_sch_<section>.py` task per section (each referencing datasheets & `docs/pinmap.csv`):
  - **`p4_sch_power`**: Protected input, TVS/eFuse, buck & LDO regulators, feedback dividers, current/voltage sense → `schematics/Power.kicad_sch`.
  - **`p4_sch_mcu`**: MCU + all `VDD`/`VDDA`/`VBAT`/`VCAP` decoupling + crystal + `NRST`/`BOOT0` + SWD/USB → `schematics/MCU.kicad_sch`.
  - **`p4_sch_peripherals`**: IMU, barometer, compass, NOR flash, microSD, bus pull-ups, CS/IRQ, ESD → `schematics/Peripherals.kicad_sch`.
  - **`p4_sch_io_stage`**: Motor outputs / JST harness / (for ESC: reusable AM32 MCU + gate driver + 3 half-bridges + shunt + prog header) → `schematics/IO_Stage.kicad_sch`.

### Phase 5 — Hierarchical Assembly, Datasheet Compliance Gate & Closed-Loop ERC *(Sequential: `pcb` + `analyzer`)*
- **`p5_sch_top`**: Assemble hierarchical root `schematics/<Board>.kicad_sch` instantiating all Phase 4 child sheets with matching hierarchical ports, `PWR_FLAG`, and unique references.
- **`p5_erc_netlist`**:
  - Run `kicad-cli sch erc --severity-error --exit-code-violations schematics/<Board>.kicad_sch`.
  - Export XML netlist (`kicad-cli sch export netlist --format kicadxml schematics/<Board>.kicad_sch -o reports/Board.net`).
  - Run **`scripts/verify_datasheet_compliance.py`** (bundled in `opencode/skills/pcb-design/scripts/`) against `docs/datasheet_checklist.json` asserting real pin counts, external flash, placed `C*`/`R*`/`L*` counts vs reference baseline, inductor attachment, USB-C `CC1`/`CC2` `Rd` + `VBUS_DET` divider, I2C/SDMMC pull-ups, and strapping pulls.
  - Run **baseline netlist diffing** + `scripts/verify_netlist.py` asserting zero severed nets and zero orphaned mid-span taps.

### Phase 6 — Constraint-First PCB Layout, Priority Routing, Planes & Fab Export *(Sequential via KiCad MCP / `pcbnew`)*
Follow **`references/mcu_layout_playbook.md`** (user's mandatory **6-step MCU layout & routing order**) and **`references/pcb_rules_schema.md`** (`pcb-rules-v1`) in this exact strict sequence — **NEVER route before constraints & placement are frozen**:
- **`p6a_pcb_rules` (`math` / `pcb`)**: Freeze **`docs/pcb_rules.json`** and matching `.kicad_pro` netclasses **first**:
  - Explicit **4/6-layer stackup contract** (exact fab stackup, e.g. `JLC04161H-7628`, and **which layer contains what**: `F.Cu` comps/RF/P0–P2, `In1.Cu` solid unbroken `GND` ref plane, `In2.Cu` split power islands, `B.Cu` low-speed overflow + `GND`).
  - **Impedance profiles** (`90 Ω` USB 2.0 HS diff, `100 Ω` MIPI CSI-2 diff, `50 Ω` single-ended HS, power/high-current widths & clearances) and **differential length-matching / intra-pair skew limits + via budgets**.
  - **Connection priority tiers**: **`P0`** (XTAL, buck-boost hot loops, `REXT`, `VAUX`) → **`P1`** (matched differential pairs) → **`P2`** (high-speed single-ended buses: `QSPI Flash`, `SPI2`) → **`P3`** (power rails & SW nodes) → **`P4`** (control/I2C/UART/GPIO/analog) → **`P5`** (`GND`/power planes & stitching vias).
- **`p6b_pcb_placement` (`pcb`)**: Apply **Playbook Steps 1–3** strictly in order:
  1. **MCU & edge connectors first** (USB, JST battery, CSI/DSI FPC, prog/GPIO headers, antenna edge keepout; rotate MCU so high-speed buses face their matching connectors).
  2. **MCU support ring** (oscillator/XTAL + load caps, decoupling caps directly at each dedicated MCU power pin, operational pull-ups/pull-downs & reset RC).
  3. **Power section with noise isolation** (place switching bucks/inductors **far away or on the opposite side** from sensitive digital/analog/RF circuitry; place **LDOs close to their dedicated rail/load**; group protection/filters cleanly). Assert **`courtyards_overlap == 0`** and **`copper_edge_clearance == 0`** before routing.
- **`p6c_priority_routing` (`pcb` / `coding`)**: Apply **Playbook Steps 4–5**:
  - **First:** length-matched traces & differential pairs (`USB`, `MIPI CSI/DSI`) + high-speed `SPI`/`QSPI`/clocks (`P0 → P1 → P2`) over an unbroken `GND` reference plane.
  - **Next:** remaining power circuitry connections (`P3`), followed by general digital & sensitive analog lines (`P4`, kept clear of switching nodes).
- **`p6d_planes_stitching` (`pcb`)**: Apply **Playbook Step 6 (`P5`)**:
  - Add clearance-checked **`GND` stitching vias** (no duplicate co-located vias!) + thermal vias under QFN/DFN pads.
  - Pour **`In1.Cu` solid unbroken `GND`**, optional **`B.Cu` `GND`**, and **`In2.Cu` split power zones** shaped to **minimize parasitic capacitance & switching interference** (keep high-`dv/dt` islands away from sensitive analog/RF/XTAL/diff pairs); fill all zones via fresh `LoadBoard` + `ZONE_FILLER`.
- **`p6e_pcb_verify_and_export` (`analyzer` + `pcb`)**:
  - Run `kicad-cli pcb drc --format json --output reports/pcb_drc.json schematics/Board.kicad_pcb`.
  - Run **`scripts/verify_pcb_compliance.py . --json-out reports/pcb_compliance.json`** (checks stackup, planes, P0 lengths, diff-pair lengths/skew/vias, bus skew, and DRC gates).
  - Render **`pcb_top_3d.png`**, **`pcb_bot_3d.png`**, and 2D copper layer plots (`F.Cu`, `In1.Cu`, `In2.Cu`, `B.Cu`) via `kicad-cli pcb render` / `export pdf` + inspect visually.
  - Export **Gerbers + Excellon drill + JLCPCB BOM & CPL CSV** only after DRC gates pass (`0` shorts, `0` courtyard overlaps, `0` edge errors, `0` unconnected items).
