# Reusable `fleet-plan` Prompt Template — Any PCB Board

> **How to use:**
> 1. Duplicate this template folder: `cp -r templates/pcb-starter workspaces/<my-new-pcb>`
> 2. Drop all downloaded PDF datasheets into `<my-new-pcb>/reference/datasheets/` (and vendor KiCad libs into `reference/kicad-libs/`).
> 3. Replace every `[PLACEHOLDER]` below, switch OpenCode to **`fleet-plan`**, and paste.

---

```text
Workspace: /path/to/<my-new-pcb>

Goal: Design [BOARD_SUMMARY — e.g. compact low-EMI power converter / MCU devboard / sensor carrier / ESC].

PHASE SCOPE (STRICT):
- Plan and execute SCHEMATICS ONLY in this plan (through ERC = 0 errors, netlist export, and datasheet compliance verification).
- Do NOT create or route the PCB yet. We will manually review the schematic first, then create a separate `.fleet/pcb_plan.json` for PCB layout & routing after the schematic is approved.

Hardware & Electrical Requirements:
1. Power input & envelope: [POWER_INPUT — voltage min/max incl. battery sag & transients, connector type, protection (fuse/TVS/reverse polarity)].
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
