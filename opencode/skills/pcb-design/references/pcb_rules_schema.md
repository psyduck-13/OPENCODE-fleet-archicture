# `pcb-rules-v1` — Constraint-First PCB Layout & Routing Schema

Every multi-layer PCB project stores its frozen physical, electrical, impedance, priority, and plane contract in **`docs/pcb_rules.json`** **before** placing footprints or routing a single trace.

## Ordered Pipeline (Mandatory — Matches `mcu_layout_playbook.md`)
1. **Constraints & Stackup Freeze** — Author `docs/pcb_rules.json` + matching `.kicad_pro` netclasses.
2. **Constraints-First Placement (Steps 1–3):**
   - **Step 1:** Place MCU(s) at optimum routing hub + hard edge-constrained connectors (USB, JST, CSI/DSI FPC, prog/GPIO headers, antenna keepout).
   - **Step 2:** Place MCU oscillator/XTAL, dedicated decoupling caps at every power pin, and operational pull-ups/pull-downs/reset RC.
   - **Step 3:** Place power section — switching bucks **far away / opposite side** from sensitive digital, analog & RF circuits; LDOs **near their dedicated rail/load**; verify `0` courtyard overlaps before routing.
3. **Priority-Based Routing (Steps 4–5: `P0 → P1 → P2 → P3 → P4`)** — Route length-matched diff pairs (`USB`, `MIPI`) & high-speed `SPI`/`QSPI`/clocks FIRST, then remaining power connections, then digital & sensitive analog (kept away from switching nodes).
4. **Ground Vias, Ground Plane & Interference-Minimized Power Zones (Step 6: `P5`)** — Add clearance-checked `GND` stitching vias (no duplicates!), solid unbroken `GND` plane (`In1.Cu`), and split power zones (`In2.Cu`) shaped to minimize parasitic capacitance & switching interference.
5. **Closed-Loop DRC + PCB Compliance Gate** — Run `scripts/verify_pcb_compliance.py .` + `kicad-cli pcb drc --format json` + 3D/2D renders (`pcb_top_3d`, `pcb_bot_3d`, `F.Cu`, `In1.Cu`, `In2.Cu`, `B.Cu`).

## Connection Priority Tiers
| Tier | Class | Examples | Routing Order |
|---|---|---|---|
| **`P0`** | Critical short local loops | XTAL (`Y2`), buck-boost hot loop (`U10`+`L1`+`CIN`/`COUT`), `CSI_REXT`, `VAUX` | 1st (keep `< 3–8 mm`, zero/min vias) |
| **`P1`** | Impedance-matched differential pairs | `USB 2.0 HS` (`90 Ω`), `MIPI CSI-2` (`100 Ω`) | 2nd (coupled, unbroken `GND` ref, length/skew matched) |
| **`P2`** | High-speed single-ended buses | `QSPI Flash`, `SPI2` (`40–80 MHz`), `CAM_MCLK` | 3rd (short, skew-bounded, `3H` spacing) |
| **`P3`** | Power rails & switching nodes | `VBAT_*`, `SW_*`, `+5V*`, `+3V3*`, `+1V1`, `+1V8`, `+2V5`, `+2V8`, `VBUS_*` | 4th (wide traces or direct via drops to `In2.Cu` plane) |
| **`P4`** | Low-speed control / IO / straps | `I2C*`, `UART*`, `SPI3`, `EN`/`BOOT`/straps, `ADC*`, `GPIO` | 5th (`F.Cu`/`B.Cu` overflow) |
| **`P5`** | Reference planes & stitching | Solid `GND` (`In1.Cu`, optional `B.Cu`), split `In2.Cu` power, thermal/GND vias | Last (auto-filled after signal routing locks) |

## Minimal `docs/pcb_rules.json` Structure
```json
{
  "schema": "pcb-rules-v1",
  "board": { "width_mm": 84.0, "height_mm": 66.0, "corner_radius_mm": 2.0, "thickness_mm": 1.6, "fab_stackup": "JLCPCB JLC04161H-7628" },
  "stackup": [
    { "layer": "F.Cu", "role": "components_and_high_speed_routing", "allowed_classes": ["P0", "P1", "P2", "P3", "P4"], "notes": "Top SMD + RF/XTAL/diff pairs" },
    { "layer": "In1.Cu", "role": "solid_gnd_reference_plane", "plane_net": "GND", "allowed_classes": ["P5"], "notes": "Unbroken return plane under P1/P2" },
    { "layer": "In2.Cu", "role": "split_power_plane", "allowed_classes": ["P3", "P5"], "notes": "Split power islands + short hops" },
    { "layer": "B.Cu", "role": "low_speed_overflow_and_gnd_pour", "plane_net": "GND", "allowed_classes": ["P2", "P3", "P4", "P5"], "notes": "Vertical overflow + GND stitch" }
  ],
  "impedance_profiles": {
    "usb2_hs_90diff": { "kind": "diff_microstrip", "target_ohm": 90, "ref_layer": "In1.Cu", "trace_width_mm": 0.18, "diff_gap_mm": 0.16, "max_intra_skew_mm": 0.5, "max_length_mm": 45.0, "max_vias": 2 },
    "mipi_csi2_100diff": { "kind": "diff_microstrip", "target_ohm": 100, "ref_layer": "In1.Cu", "trace_width_mm": 0.15, "diff_gap_mm": 0.20, "max_intra_skew_mm": 0.25, "max_length_mm": 50.0, "max_vias": 2 },
    "se_50ohm_hs": { "kind": "se_microstrip", "target_ohm": 50, "ref_layer": "In1.Cu", "trace_width_mm": 0.20, "max_length_mm": 45.0, "max_vias": 2 },
    "power_high_current": { "kind": "power", "trace_width_mm": 0.40, "clearance_mm": 0.20 },
    "power_rail": { "kind": "power", "trace_width_mm": 0.25, "clearance_mm": 0.15 },
    "default_signal": { "kind": "signal", "trace_width_mm": 0.15, "clearance_mm": 0.13 }
  },
  "diff_pairs": [
    { "name": "USB_HS", "p_net": "USB_HS_DP", "n_net": "USB_HS_DM", "profile": "usb2_hs_90diff", "priority": "P1" }
  ],
  "single_ended_buses": [
    { "name": "QSPI_FLASH", "nets": ["FLASH_CLK", "FLASH_CS_N", "FLASH_D0_D", "FLASH_D1_Q", "FLASH_D2_WP", "FLASH_D3_HOLD"], "profile": "se_50ohm_hs", "priority": "P2", "max_skew_mm": 5.0 }
  ],
  "critical_local_loops": [
    { "name": "P4_XTAL_40M", "nets": ["P4_XTAL_P", "P4_XTAL_N"], "refs": ["U1", "Y2", "C38", "C39"], "max_length_mm": 15.0, "priority": "P0" }
  ],
  "power_planes": [
    { "layer": "In1.Cu", "net": "GND", "required": true },
    { "layer": "In2.Cu", "net": "+3V3", "required": true }
  ],
  "placement_constraints": {
    "edge_connectors": { "J2": "north", "J3": "west", "J1": "south_west", "J6": "east" },
    "zero_courtyard_overlaps": true
  },
  "drc_gates": {
    "max_courtyard_overlaps": 0,
    "max_copper_edge_errors": 0,
    "max_shorting_errors": 0,
    "max_tracks_crossing": 0
  }
}
```
