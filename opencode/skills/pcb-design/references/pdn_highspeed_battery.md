# PCB Design Rule Packs (PDN · High-Speed/RF · Battery · Connectivity Hygiene)

## 1. High-Current / Power Delivery Network (PDN)
- **Copper weight & trace sizing:** Use 2oz–4oz copper for >20A ESC/motor rails; verify IPC-2152 trace width for ΔT ≤ 20 °C and add copper pours/planes rather than thin traces.
- **Thermal vias:** Place thermal via arrays (0.3 mm drill / 0.6 mm pad, tented or plugged per fab) under exposed QFN/DFN/MOSFET thermal pads stitched to inner/bottom GND planes.
- **Input protection:** Always include reverse-polarity protection (P-FET or ideal diode), appropriately rated TVS diode (e.g. SMBJ/SMCJ matched to max battery S-count), and eFuse/polyfuse on logic rails.
- **Decoupling placement:** Place 100 nF ceramics as close as physically possible to every `VDD`/`VDDA`/`VCAP` pin with short direct vias to the ground plane; never daisy-chain high-di/dt return paths.

## 2. High-Speed & RF Routing
- **Differential pairs (USB D+/D-, CAN, MIPI):** Length-match within spec, route as coupled 90 Ω (USB) or 120 Ω (CAN) differential pairs over an **unbroken reference ground plane**.
- **Return-path continuity & 3H rule:** Never cross plane splits under high-speed traces; keep parallel high-speed traces spaced ≥ 3× dielectric height (3H) to minimize crosstalk.
- **RF / Compass / Crystal keep-out zones:** Enforce sacred clearance voids (no copper pour/traces under antennas/magnetometers where specified by datasheet), guard rings around crystals, and short symmetric crystal traces.

## 3. Battery & Power Management
- **LDO vs Buck/Boost trade-off:** Use synchronous buck for high ΔV (`VBAT -> 5V`), low-noise LDO for clean analog/IMU rails (`5V -> 3.3V_ANALOG`, `3.3V_MCU`), and verify thermal dissipation `Pd = (Vin - Vout) * Iload`.
- **Feedback divider verification:** Double-check `Vout = Vref * (1 + Rtop / Rbot)` with standard 1% E96 resistor values and feedforward cap if required by datasheet.
- **Cell protection & thermals:** For battery chargers/BMS include protection ICs (OVP/UVP/OCP), NTC thermistor with JEITA profile, and calculate sleep-current / battery-life budgets.

## 4. Schematic Connectivity Hygiene & Pre-Flight Gates
- **No orphaned mid-span taps:** Wires joining a bus or net must terminate cleanly on a pin or explicit junction dot.
- **Mandatory bus pull-ups:** I2C (`SDA`/`SCL`: 2.2 kΩ–4.7 kΩ to rail), SPI `CS` pull-ups so shared-bus devices stay deselected during MCU reset, `NRST` RC network, `BOOT0` pulldown.
- **Netlist diffing:** When modifying an existing schematic, export `before.net` and `after.net` via `kicad-cli sch export netlist` and diff nets/pins to guarantee zero accidental disconnects.
- **JLCPCB/LCSC manufacturing export:** Verify every BOM line has `Designator`, `Comment`, `Footprint`, `LCSC Part #`, and export matching `CPL.csv` (`Designator`, `Mid X`, `Mid Y`, `Layer`, `Rotation`) + Gerbers + Excellon drill files.
