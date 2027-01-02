# MCU Layout & Routing Playbook (Mandatory 6-Step Order)

Follow this exact **6-step engineering sequence** on every microcontroller (MCU/SoC/wireless module) PCB project. Record board-specific constraints in `docs/pcb_rules.json` (`pcb-rules-v1`) before placing parts.

## Step 1 — MCU & Constrained Edge Connectors First
- Place the **main MCU(s) / SoC(s) / wireless modules** at the optimum routing hub, **rotated so high-speed buses (USB, CSI/DSI, Flash, SPI, XTAL) directly face their matching connectors/ICs**.
- Lock all components with hard mechanical/edge constraints:
  - **USB / USB-C** flush on board edge (clear plug clearance).
  - **Battery / power JST / XT** connectors on edge.
  - **Camera / Display FPC (CSI/DSI)** on edge with unobstructed ribbon exit.
  - **Programming / debug / UART / SWD** and **GPIO headers** on accessible outer edges.
  - **External antenna / IPEX / PCB antenna** keepout clear on outer edge.
- Reserve mounting holes (`NPTH`) and enforce `0` courtyard overlaps before moving on.

## Step 2 — MCU Support Ring (Oscillator, Decoupling & Straps)
- **Crystal / oscillator (`Y*`) + load capacitors:** place immediately adjacent to MCU `XTAL_P/N` pins (`< 5–10 mm`, symmetric, minimal/zero vias, away from board edges and switchers).
- **Decoupling capacitors (`100 nF` + bulk):** place directly next to **each dedicated MCU power pin** (`VDD`, `VDDA`, `VDD_HP`, `VDD_IO`, `VDD_PSRAM`, `VCAP`, `VDD_MIPI`) — never grouped far away or daisy-chained.
- **Operational pull-ups / pull-downs & reset RC:** place `EN`/`NRST` RC network, `BOOT`/strapping resistors, and bus pull-ups (`I2C`, `SDMMC`, `SPI CS`) close to their MCU pins.

## Step 3 — Power Section Placement (Noise Isolation First)
- **Switching bucks / buck-boosts (`TPS6213x`, `TPS63070`, etc.):** place as a tight hot loop (`IC + inductor + CIN + COUT + CVAUX`), **positioned as far away as practical — or on the opposite side of the board — from sensitive digital, analog, RF, and crystal circuitry** so high-`di/dt` / `dv/dt` switching fields do not couple into them.
- **LDOs (`TLV755*`, etc.):** place each LDO **close to its dedicated rail / load** (e.g. analog/camera/PSRAM/RF LDO near that consumer) with tight input/output caps.
- **Input protection & filters:** keep fuse, TVS, reverse-polarity FET, power-MUX, and ferrite beads grouped cleanly at the power entry / rail boundary.
- Verify **`courtyards_overlap == 0`** across the whole board before routing a single trace.

## Step 4 — Priority Routing (High-Speed & Length-Matched First)
Route while copper channels are wide open, strictly in this order:
1. **Differential pairs & length-matched signals:** USB 2.0 HS `D+/D-` (`90 Ω` diff), MIPI `CSI`/`DSI` (`100 Ω` diff), Ethernet/CAN, matched within skew budget (`≤ 0.25–0.50 mm`), routed over an **unbroken `GND` reference plane**.
2. **High-speed single-ended buses:** `QSPI` Flash, fast `SPI` (`40–80 MHz`), `CAM_MCLK`, `RMII`, and `XTAL` traces (short, symmetric, `3H` spacing to reduce crosstalk).
3. Keep critical switching-node loops (`SW_*`, `L1`–`L2`) ultra-short and tight right at the switcher.

## Step 5 — Remaining Power, Digital & Analog Connections
- Route the **rest of the power circuitry connections** (enable, `PG`, feedback dividers `FB`, voltage-sense dividers, power-mux control, input protection paths).
- Route **general digital signals** (`UART`, `I2C`, `GPIO`, buttons, `EN`/`BOOT`, headers) using `F.Cu` + `B.Cu` overflow.
- Route **sensitive analog lines** (`ADC*`, `VBAT_SENSE`, `REXT`, audio/sensor signals) cleanly **separated from buck switch nodes and fast digital buses**.

## Step 6 — Ground Vias, Ground Plane & Interference-Minimized Power Zones
- Drop **clearance-checked `GND` stitching vias** (no duplicate co-located vias; avoid solder-mask bridges on fine-pitch pads) and thermal via arrays under QFN/DFN exposed pads.
- Pour the **solid, unbroken `GND` reference plane** (`In1.Cu` on 4-layer; secondary `GND` fill on `B.Cu`).
- Pour **power planes / split zones** (`In2.Cu`) **carefully shaped to minimize parasitic capacitance, inter-plane coupling, and switching interference**:
  - Keep **switching nodes (`SW_*`) and high-`dv/dt` islands away from sensitive analog/RF/XTAL/diff-pair areas** (avoid overlapping noisy power polygons with high-impedance analog traces).
  - Keep each power island (`+3V3`, `+3V3_C5`, `+1V1`, `+5V_BAT`) scoped strictly to its own region with clean clearance gaps (never run a power split under a high-speed differential pair).
- Finish by refilling zones (`LoadBoard` → `ZONE_FILLER`), running **`kicad-cli pcb drc --format json`**, running **`scripts/verify_pcb_compliance.py`**, and inspecting 3D/2D layer renders.
