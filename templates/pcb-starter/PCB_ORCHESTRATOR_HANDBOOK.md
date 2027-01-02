# Fleet Orchestrator PCB Design Handbook *(Any Board / Reusable Playbook)*

Use this handbook for **any** PCB project — power converters, MCU devboards, sensor carriers, flight controllers, ESCs, or mixed-signal boards — from an empty directory through verified schematics, iterative revisions, constraint-first PCB layout, routing, DRC, and fabrication export.

Companion skill references:
- [SKILL.md](file:///home/dum-e/LLM-Benchmark/opencode-fleet-architect/opencode/skills/pcb-design/SKILL.md) — end-to-end `pcb-design` workflow
- [mcu_layout_playbook.md](file:///home/dum-e/LLM-Benchmark/opencode-fleet-architect/opencode/skills/pcb-design/references/mcu_layout_playbook.md) — mandatory 6-step MCU/power placement & routing order
- [pcb_rules_schema.md](file:///home/dum-e/LLM-Benchmark/opencode-fleet-architect/opencode/skills/pcb-design/references/pcb_rules_schema.md) — `pcb-rules-v1` stackup, impedance, skew & `P0–P5` priority tiers

---

## 1. Create the Project Directory

Create a dedicated workspace directory `<project-dir>` inside the repo (or anywhere accessible to Fleet):

```bash
mkdir -p <project-dir>/{.fleet,reference/datasheets,reference/kicad-libs,docs,bom,schematics,scripts,reports}
```

| Folder | Purpose |
|---|---|
| `reference/datasheets/` | Every manually downloaded manufacturer PDF datasheet & errata |
| `reference/kicad-libs/` | Vendor `.kicad_sym`, `.kicad_mod`, and `.step` 3D models not in KiCad's built-in libs |
| `docs/` | Generated `ic_specs/*.json`, `datasheet_checklist.json` (`v2`), `power_budget.md`, `pinmap.csv`, `interface.md`, `pcb_rules.json` |
| `bom/` | Expanded ref-per-passive `BOM.csv` (one unique ref per capacitor, resistor, inductor, etc.) |
| `schematics/` | `.kicad_pro`, `.kicad_sch`, `.kicad_pcb`, `sym-lib-table`, `fp-lib-table` |
| `scripts/` | Modular Python builders (`gen_sch_*.py`, `build_pcb.py`, verifiers, renderers) |
| `reports/` | ERC/DRC JSON, XML netlist, compliance JSON, PDFs, Specctra `.dsn`/`.ses`, fab exports |
| `.fleet/` | `plan.json` (schematics), `pcb_plan.json` (PCB layout/routing), `STATUS.md`, and immutable rollback snapshots in `.fleet/revisions/` |

---

## 2. Component Selection & Datasheet Download Checklist

Download **real manufacturer PDFs** for every active and critical part into **`<project-dir>/reference/datasheets/`** before running `fleet-plan`. Never let workers guess pinouts, straps, or resistor dividers.

| Block / Category | What to Gather & Verify |
|---|---|
| **Main MCU / SoC / Wireless Module** | Datasheet PDF **plus latest silicon Errata**, reference design / EV-board schematic PDF, strapping & boot-mode pin requirements |
| **Power ICs (Buck / Boost / Buck-Boost / LDO / Power MUX)** | Exact IC datasheet PDF (check `VIN` min/max incl. battery sag & transients, UVLO, switching frequency, `I_limit`, `V_ref`, `VAUX`/`INTVCC` caps, spread-spectrum/EMI options) |
| **Inductors & EMI Filters** | Exact shielded inductor / ferrite bead PDF (`L`, `I_sat ≥ 1.2–1.3 × I_peak`, DCR, package footprint) |
| **Crystals / Oscillators / Memory** | Crystal PDF (`C_L` load cap calculation), external NOR/PSRAM/EEPROM flash PDF (voltage range vs clock speed) |
| **Protection & Switching** | Fuse / PPTC, TVS clamp (`V_RWM` above max input rail), reverse-polarity MOSFET or ideal diode, ESD arrays (USB/CSI/HDMI/Ethernet) |
| **Connectors & Peripherals** | Exact mechanical/pinout drawings for battery, USB, programming headers, FPC camera/display connectors, sensors, transceivers |
| **Missing KiCad Libraries** | Download `.kicad_sym`, `.kicad_mod`, and `.step` files from SnapEDA / UltraLibrarian / DigiKey / LCSC (`easyeda2kicad`) into `reference/kicad-libs/` |

> **Rule:** Check `BOM` current ratings for worst-case operating conditions (for example, minimum battery voltage in boost mode) and derate MLCC voltage ratings for DC bias.

---

## 3. Recommended Fleet Resource Allocation

Use your strongest reasoning endpoints for planning, datasheet auditing, and verification, and assign modular coding/script tasks across healthy ZeroTier workers and cloud endpoints.

| Task Role / Phase | Recommended Endpoint Type | Current Example (from live config) | Notes |
|---|---|---|---|
| **Planning, Clarifying Qs, Replan & Final Audit** | Cloud reasoning (`openai` / `antigravity`) | `openai` (`gpt-6.2-astra`) / `antigravity` (`gemini-4-neon-medium`) | Best for Step 0 questions, formula checks, and `fleet_update_plan` delta edits |
| **Per-IC Spec Extraction (`docs/ic_specs/*.json`)** | Agentic disk-read (`nemotron` / `openai`) | `nemotron` (`nvidia/nemotron-3-ultra-550b-a55b`) | Reads PDFs via `pdftotext` — avoid small local/direct-HTTP endpoints for PDF parsing |
| **Power Math / `expand_passives.py` / BOM CSV** | Fast local coder | `lenovo-i9` / `3` (`echo_point`) (`qwen2.5-coder:14b`) | Deterministic Python scripts |
| **Modular Schematic Builders (`gen_sch_*.py`)** | Strong coder + local workers | `nemotron` + `asus-tuf` (`gpt-oss:20b`) / `lenovo-i9` | Keep **1 primary Python script per task** so outputs stay compact and untruncated |
| **ERC / DRC / Compliance Verifier Scripts** | Fast local coder | `3` (`echo_point`) / `asus-tuf` | Small CLI wrapper/checker scripts |
| **PCB Rules (`p6a`), Placement & Routing Scripts** | Strong reasoning/coder + local render/verify | `nemotron` (complex geometry) + `lenovo-i9` / `3` (verify/render) | Best constraint-first placement & rule fidelity |

> Before clicking **▶ Start**, toggle **off** any endpoint you do not want assigned inside the **Inspection & Setup** widget (for example, leave `deepseek` off if restricting execution to ZeroTier + `nemotron`).

---

## 4. Preflight Checklist

1. Open **Fleet-Control** (`Inspection & Setup` + `Graph View` — grouped and draggable together under XWayland/`xcb`).
2. Confirm:
   - **`pcb: ON`** and **`coding: ON`** (turn `cad` / `blender` OFF unless needed)
   - **`Replan AI:`** pinned to your preferred planner/verifier (`openai` or `antigravity`)
   - Desired ZeroTier worker nodes show green **`IDLE`**
3. Confirm background services are running:
   - `opencode serve --service`
   - `KiCAD-MCP-Server`
   - `fleet-node-agent.service` (on local/remote worker nodes)
4. **Open a fresh OpenCode session** (or reload the **`fleet-v2`** MCP server) after any server code update so tools like **`fleet_update_plan`** and **`fleet_plan_revisions`** are loaded.

---

## 5. Starting the Planning Phase (`fleet-plan`, Schematics Only)

Switch OpenCode to **`fleet-plan`** mode and paste this reusable template (replace every `[PLACEHOLDER]`):

```text
Workspace: /path/to/<project-dir>

Goal: Design [BOARD_SUMMARY — e.g. compact low-EMI power board / MCU devboard / sensor carrier].

PHASE SCOPE (STRICT):
- Plan and execute SCHEMATICS ONLY in this plan (through ERC = 0 errors, netlist export, and datasheet compliance verification).
- Do NOT create or route the PCB yet. We will manually review the schematic first, then create a separate `.fleet/pcb_plan.json` for PCB layout & routing after the schematic is approved.

Hardware & Electrical Requirements:
1. Power input & envelope: [POWER_INPUT — voltage min/max incl. battery sag & transients, connector type, protection].
2. Output rails / regulators: [OUTPUT_RAILS — exact voltages, target continuous & peak currents, regulation/EMI requirements].
3. Key ICs & modules: [KEY_COMPONENTS — exact MPNs; read every PDF in reference/datasheets/ before specifying any pin, formula, strap, capacitor, or inductor — never guess!].
4. Peripherals, interfaces & IO: [PERIPHERALS — USB, SPI, I2C, UART, CSI/DSI, Ethernet, programming port, GPIO headers, LEDs, test points].
5. Size, thermal & EMI constraints: [CONSTRAINTS — target board dims, layer count target, shielding/filtering, noise isolation].
6. Reference docs & strict rules:
   - Read every file in reference/datasheets/ and reference/kicad-libs/.
   - Create per-IC specs in docs/ic_specs/ and docs/datasheet_checklist.json (v2) with exact datasheet page citations, formulas, and derating.
   - Use real manufacturer KiCad symbols & footprints only (no synthetic placeholder boxes).
   - Expand passives to one unique BOM row/ref per component.

Before finalizing the plan:
- Ask all necessary clarifying questions covering ambiguities in power, component variants, connectors, modes, filtering, test points, and later PCB layer count/size.
- Keep execution tasks modular (1 primary Python builder script or verification task per node) and assign execution strictly to enabled worker endpoints: [ALLOWED_EXECUTION_ENDPOINTS].
```

### After Answering Clarifying Questions
1. Review the saved **`<project-dir>/.fleet/plan.json`**, **`feasibility_score`**, and **`capability_findings`**.
2. Supply any flagged missing PDFs, errata, or KiCad symbols/footprints **before** starting execution.

---

## 6. Execution, Monitoring & Schematic Review

1. Open **Pipeline Board** → select **`<project-dir> — plan.json`** in the session dropdown.
2. Adjust any card's endpoint dropdown if needed (use the **`P1/P2` priority spinbox** when multiple active tasks share the same node in series).
3. Click **`▶ Start`** (or switch OpenCode to **`fleet-execute`**).
4. Monitor cards and take the right action:
   - **`RUN #1/N` (cyan):** actively running on its assigned node.
   - **`VERIFIED` (green):** target file(s) created and `verify_cmd` passed.
   - **`FIX #k/N` (purple/magenta):** verification failed; automatic retry loop running.
   - **`NEEDS INPUT` / `📌 ISS` (amber):** missing file, datasheet fact, or user decision — resolve inside the card's **Issues** tab instead of blindly replanning.
   - **`MAX FAIL` / `FATAL` (red):** inspect **Report** & AI root-cause diagnosis before retrying, editing, or splitting.
5. **Mandatory Schematic Exit Gates (before moving to PCB):**
   - `kicad-cli sch erc --severity-error --exit-code-violations schematics/<Board>.kicad_sch` → **`0` errors**
   - `reconcile_ic_specs.py` + `verify_datasheet_compliance.py` → **`PASS` (`0` errors, `0` warnings)**
   - Export schematic PDF (`kicad-cli sch export pdf`) and **manually review** every IC pin, strapping pin, divider formula, inductor `I_sat`, and capacitor voltage rating.

---

## 7. Iterating on Any Plan Safely (Revisions, Diffs & Rollback)

Never overwrite a working plan blindly. Use **`fleet_update_plan`** for all post-review modifications:

| Operation | What Happens to Data | Pipeline Board Visuals |
|---|---|---|
| **`add`** | Appends new task + check | New card with **`ADDED`** badge |
| **`edit`** | Records field-level before→after `change_diff`; resets **only** the edited task to `redo`; soft-flags downstream `passed` tasks with `needs_review` | **`CHANGED (N)`** + **`REDO`** card; full `+`/`-`/`~` diff in Inspector; downstream shows **`REVIEW`** badge |
| **`discard`** | Marks old task `discarded`, archives its checks, excludes from active `X/Y` & phase gates | Muted card with **strikethrough title** & **`DISCARDED`** badge |
| **`replace`** | Keeps old task as `superseded` (`replaced_by`), inserts replacement(s), rewires downstream `depends_on` | Old card **`REPLACED`**, dashed **amber** arrow → **`NEW REPL`** card |
| **`split`** | Keeps parent as `split` (`split_into`), inserts child subtasks, rewires downstream `depends_on` | Parent **`SPLIT`**, dashed **indigo** arrows → smaller indented **`SUBTASK`** boxes (`244×112`) |

### Built-In Protection & Undo Controls
- **Overwrite guard:** `fleet_save_plan` defaults to `mode="guard"` and refuses to wipe any plan containing progress (`ok: false, guarded: true`). Use **`fleet_update_plan`** for deltas, `mode="merge"` to keep untouched `passed` tasks intact, or `mode="overwrite"` only for intentional resets (still auto-backs up first).
- **Immutable snapshots:** every delta update, overwrite, auto/manual replan, and restore writes **`.fleet/revisions/rev_XXXX.json`**.
- **Pipeline Board toolbar:**
  - Separate active vs archived counts: e.g. `Pipeline: 100%  (6/6 active • 2 archived · 6/6 checks)`
  - **`History: ON / OFF`** toggles archived cards and dashed lineage arrows
  - **`Rev:` dropdown + `↺ Restore`** performs 1-click rollback (auto-backing up current state first so undo is undoable)

---

## 8. Moving to PCB Layout, Routing & Fab Export (`.fleet/pcb_plan.json`)

Once schematics are approved **100%**, create a **separate `.fleet/pcb_plan.json`** in the same `<project-dir>` so your verified schematic `plan.json` stays green and permanently preserved in the Pipeline Board dropdown.

Follow the **`pcb-design`** skill's strict 5-stage sequence (**6-step MCU/power layout order**):

1. **`p6a_pcb_rules`:** freeze `docs/pcb_rules.json` (`pcb-rules-v1`) & `.kicad_pro` netclasses — explicit stackup (`4-layer JLCPCB JLC04161H-7628` recommended for high-speed or low-EMI boards), impedance profiles, length-matching/skew/via budgets, and **`P0 → P5`** connection priority tiers.
2. **`p6b_placement`:**
   - **Step 1:** MCU/main ICs + edge connectors (USB, battery, FPC, headers, antenna keepout; orient buses toward matching connectors).
   - **Step 2:** Support ring right at pins (XTAL + load caps, dedicated decoupling caps, operational pull-ups/pull-downs & reset RC).
   - **Step 3:** Power section with noise isolation (switching bucks/inductors tightest hot loop, placed **away from** sensitive digital/analog/RF; LDOs right beside their dedicated load rails).
   - Assert **`courtyards_overlap == 0`** and **`copper_edge_clearance == 0`** before routing.
3. **`p6c_routing`:**
   - **Step 4:** Priority length-matched / differential pairs & high-speed buses (`P0 → P1 → P2`) over an unbroken `GND` reference plane.
   - **Step 5:** Remaining power connections (`P3`), then digital & analog signals (`P4`).
   - *(Tip: if running FreeRouting `v2.6.0` on a clean unrouted Specctra `.dsn`, use Temurin JRE 25 with `--gui.enabled=false --optimizer.enabled=false` so it writes `.ses` promptly without stalling in the optimizer.)*
4. **`p6d_planes_stitching`:**
   - **Step 6 (`P5`):** clearance-checked `GND` stitching vias (no duplicates!) + thermal vias under exposed pads + solid unbroken `In1.Cu` `GND` plane + non-overlapping `In2.Cu` power zones + optional `B.Cu` `GND` pour.
   - **KiCad 9 SWIG rule:** ALWAYS run `ZONE_FILLER(b).Fill(b.Zones())` in a **separate fresh `/usr/bin/python3` subprocess** after `board.Add`/`Remove` (never in the same process).
5. **`p6e_verify_and_export`:**
   - `kicad-cli pcb drc --format json --output reports/pcb_drc_final.json schematics/<Board>.kicad_pcb` → target **`Errors: 0 | Unconnected Items: 0`**
   - `verify_pcb_compliance.py . --json-out reports/pcb_compliance_final.json` → **`PASS (errors=0)`**
   - Render `pcb_top_3d.png`, `pcb_bot_3d.png`, and 2D copper layer plots (`F.Cu`, `In1.Cu`, `In2.Cu`, `B.Cu`) via `kicad-cli pcb render` / `export pdf` (note: `pdftoppm -singlefile` appends `.png` automatically — omit `.png` from the output prefix!).
   - Inspect inner-layer tracks, diff-pair/bus skew, stitching density, and silkscreen warnings before exporting **Gerbers + Excellon drill + JLCPCB BOM & CPL CSV**.
