# `docs/datasheet_checklist.json` Schema (`v2` + `ic_specs/*.json`)

Every PCB project MUST lock **per-IC electrical contracts** in `docs/ic_specs/<ref>_<mpn>.json` and deterministically merge them with `scripts/reconcile_ic_specs.py` into **`docs/datasheet_checklist.json` (`schema: "datasheet-checklist-v2"`)** *before* creating `bom/BOM.csv` or any schematic builder.

(`verify_datasheet_compliance.py` remains 100% backward-compatible with legacy `datasheet-checklist-v1` checklists.)

## 1. Per-IC Spec File: `docs/ic_specs/<ref>_<mpn>.json`

Every IC/module MUST populate **all 10 mandatory sections**. If a section truly does not apply to that IC, mark it `{"not_required": true, "citation": "p.XX"}` — **never silently omit a section**.

```json
{
  "schema": "ic-spec-v1",
  "ref": "U1",
  "mpn": "ESP32-P4NRW32X",
  "symbol": "Espressif:ESP32-P4",
  "package": "QFN-104 (10x10mm)",
  "min_pins": 105,
  "requires_external_flash": true,
  "flash_ref": "U6",
  "datasheet": {
    "id": "esp32-p4",
    "file": "reference/datasheets/esp32-p4_datasheet_en.pdf",
    "revision": "v0.7",
    "target_silicon_revision": "v3.0+",
    "source": "pdf_cited",
    "revision_gap_note": "Local PDF is v0.7; verify Rev v3.0+ errata before fab."
  },
  "sections": {
    "power_on_sequencing": { "items": [] },
    "operating_modes": { "modes": ["normal_boot", "download_flash", "deep_sleep", "reset", "jtag_debug"] },
    "logical_digital": { "items": [] },
    "analog_reference": { "items": [] },
    "oscillator_clock": { "items": [] },
    "resistor_networks": { "items": [] },
    "capacitors": { "items": [] },
    "filters_emc_protection": { "items": [] },
    "peripherals": { "items": [] },
    "validation_layout": { "items": [] }
  },
  "power_pins": [
    {
      "id": "U1.power.VDD_MIPI_DPHY",
      "pin": "41",
      "name": "VDD_MIPI_DPHY",
      "min_v": 2.25,
      "nom_v": 2.5,
      "max_v": 2.75,
      "source": "pdf_cited",
      "citation": "ESP32-P4 DS Recommended Operating Conditions"
    }
  ],
  "strapping_pins": [
    {
      "id": "U1.strap.GPIO36",
      "pin": "68",
      "name": "GPIO36",
      "default": "floating",
      "require_pull": true,
      "target_level": "high",
      "target_mode": "joint_download_boot",
      "source": "pdf_cited",
      "citation": "esp32-p4_p37.txt Table 3-3 (GPIO35=0, GPIO36=1)"
    }
  ],
  "mode_pins": [
    {
      "id": "U10.mode.MODE_PIN",
      "pin": "5",
      "name": "MODE",
      "tie_to": "VBUS_HS",
      "truth_table_mode": "automatic_priority_mode",
      "source": "pdf_cited",
      "citation": "TI TPS2116 DS Sec 7.3.1 (MODE=VIN1)"
    }
  ],
  "dividers": [
    {
      "id": "U13.calc.CORE_FB",
      "kind": "fb_vout",
      "top_r": "R5",
      "bot_r": "R57",
      "vref": 0.8,
      "target_min": 1.05,
      "target_max": 1.15,
      "citation": "TI TPS62130 DS Vout=0.8*(1+R1/R2)"
    }
  ],
  "crystal_calcs": [
    {
      "id": "U1.xtal.Y2",
      "ref": "Y2",
      "freq_hz": 40000000,
      "cl_pf": 10.0,
      "cstray_pf": 4.0,
      "caps": ["C38", "C39"],
      "tol_pct": 25.0,
      "citation": "CL1=CL2=2*(CL-Cstray)"
    }
  ],
  "rc_delays": [
    {
      "id": "U1.reset.CHIP_PU",
      "r_ref": "R13",
      "c_ref": "C40",
      "min_ms": 1.0,
      "citation": "t_RC = R*C >= 1ms power-on reset"
    }
  ],
  "led_limits": [
    {
      "id": "U3.led.ETH_LED1",
      "r_ref": "R39",
      "v_sup": 3.3,
      "v_f": 2.0,
      "max_ma": 10.0,
      "citation": "LAN8720A DS LED driver rating"
    }
  ],
  "coupled_requirements": [
    {
      "id": "U3.coupled.REFCLKO_25M",
      "description": "25 MHz crystal Y1 requires nINTSEL=0 (pull LOW) and LED2 active-high cathode to GND.",
      "if_ref": "Y1",
      "if_value_contains": "25",
      "require_straps": [{ "ref": "U3", "pin": "2", "target_level": "low" }],
      "require_pin_nets": [{ "ref": "J8", "pin": "12", "net": "GND" }],
      "citation": "LAN8720A DS nINTSEL/LED2 truth table"
    }
  ]
}
```

## 2. Deterministic Merge: `scripts/reconcile_ic_specs.py`
Merges `docs/ic_specs/*.json` + board-level `rails` map (e.g. `{"+5V": 5.0, "+3V3": 3.3, "+2V5": 2.5, "+1V8": 1.8, "+1V1": 1.1}`) into `docs/datasheet_checklist.json` (`schema: "datasheet-checklist-v2"`) and asserts:
1. All **10 mandatory sections** exist on every IC spec (or explicit `not_required: true` + `citation`).
2. Every `power_pins[]` `[min_v, max_v]` window is satisfied by at least one declared rail in `rails{}` (missing `+2V5` rail → **hard error**).
3. No contradictory strap polarities exist on the same `(ref, pin)`.
4. Collects every item's `id` into `required_spec_ids[]` so `plan_analyzer.py` enforces **100% Spec → Task coverage**.
5. Surfaces all `source: "missing_pdf"` / `"inferred"` items as explicit warnings (errors under `--strict-sources`).

## 3. Verification Rules Enforced by `scripts/verify_datasheet_compliance.py` (`v2`)
All `v1` checks **plus**:
1. **`power_pins[]` voltage window:** Maps connected net → `rails{}` voltage and fails if outside `[min_v, max_v]`.
2. **`strapping_pins[]` polarity:** Checks actual pull resistor terminates at a **supply rail** (`target_level: "high"`) or **`GND`** (`target_level: "low"`), matched by pin number and/or pinfunction.
3. **`mode_pins[]` exact tie:** Asserts `(ref, pin)` connects to `tie_to` (or one of `tie_to_any`).
4. **`dividers[]` math:** Parses actual `R*` values from `Board.net` (`37.4k 1%`, `10k`, `15k`, `49.9R`) and verifies `fb_vout`, `voltage_sense` (`vdet_max`), and `pr1_threshold`.
5. **`crystal_calcs[]` math:** Parses actual `C*` values and checks `2 * (cl_pf - cstray_pf)` within `tol_pct`.
6. **`rc_delays[]` math:** Computes `R * C * 1000` ms and checks `>= min_ms`.
7. **`led_limits[]` math:** Computes `(v_sup - v_f) / R * 1000` mA and checks `<= max_ma`.
8. **`coupled_requirements[]`:** Enforces cross-part/cross-pin dependencies when `if_ref` matches.
9. **100% `required_spec_ids[]` coverage** (when `--plan <plan.json>` is supplied).
