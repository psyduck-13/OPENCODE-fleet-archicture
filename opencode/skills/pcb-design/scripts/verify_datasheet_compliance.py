#!/usr/bin/env python3
"""Datasheet-anchored compliance verifier for KiCad XML netlists (Python 3 stdlib only).

Checks `reports/Board.net` (and optional `bom/BOM.csv`) against `docs/datasheet_checklist.json`
to catch block-diagram shortcuts BEFORE a board is ever declared complete:
  - Real package/pin counts (including EP) for every listed IC and connector
  - Mandatory external NOR flash when `requires_external_flash` is true
  - Actual placed passive counts (C*, R*, L*) vs checklist minimums & reference board baseline
  - Switching regulator inductor attachment (L*)
  - I2C / SDMMC pull-up resistors (R*)
  - USB-C CC1/CC2 5.1k Rd pull-down resistors & VBUS_DET voltage divider resistors
  - Floating strapping pin pull resistors
  - Placeholder rejection (TBD / TODO / N/A / ?) inside the checklist itself

Usage:
  python3 verify_datasheet_compliance.py <workspace_dir>
      [--checklist docs/datasheet_checklist.json]
      [--netlist reports/Board.net]
      [--json]
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
from typing import Any

_PLACEHOLDERS = {"", "tbd", "todo", "n/a", "na", "?", "-", "xxx", "placeholder"}
_FLASH_RE = re.compile(r"(?:W25Q|GD25|MX25|AT25|IS25|S25FL|FLASH|NOR)", re.IGNORECASE)
_PWR_RAILS = {"GND", "AGND", "PGND", "DGND", "VSS"}
_POWER_PIN_RE = re.compile(r"^(?:VDD|VCC|AVDD|DVDD|VBAT|GND|VSS|AGND|PGND|DGND|FB_DCDC|VOS)\b", re.IGNORECASE)
_SUPPLY_HINT_RE = re.compile(r"(?:^\+?\d+(?:\.\d+)?V\d*|^\+?V(?:CC|DD|BAT|BUS|IN|3V3|5V))", re.IGNORECASE)
_SI_R_MULT = {"": 1.0, "R": 1.0, "K": 1e3, "M": 1e6}
_SI_C_MULT = {"P": 1e-12, "N": 1e-9, "U": 1e-6, "µ": 1e-6, "M": 1e-3, "": 1.0}


def _parse_ohms(val: str) -> float | None:
    s = str(val or "").strip().split()[0].upper()
    m = re.match(r"^(\d+(?:\.\d+)?)(R|K|M)?(?:Ω|OHM|OHMS)?$", s)
    if m:
        return float(m.group(1)) * _SI_R_MULT.get(m.group(2) or "", 1.0)
    # Handle European notation like 4K7, 49R9
    m2 = re.match(r"^(\d+)([RKM])(\d+)$", s)
    if m2:
        return float(f"{m2.group(1)}.{m2.group(3)}") * _SI_R_MULT[m2.group(2)]
    return None


def _parse_farads(val: str) -> float | None:
    s = str(val or "").strip().split()[0]
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([pnuµmPNUM]?)[fF]?$", s)
    if not m:
        return None
    mult = _SI_C_MULT.get(m.group(2).upper() if m.group(2) != "µ" else "µ", None)
    if mult is None:
        return None
    return float(m.group(1)) * mult


def _is_gnd_net(name: str) -> bool:
    return str(name or "").strip().upper().lstrip("/") in _PWR_RAILS


def _is_supply_net(name: str, known_rails: dict[str, float]) -> bool:
    nn = str(name or "").strip().lstrip("/")
    if nn in known_rails and known_rails[nn] > 0.5:
        return True
    if _is_gnd_net(nn):
        return False
    return bool(_SUPPLY_HINT_RE.match(nn))


def _resolve_rail_voltage(net_name: str, known_rails: dict[str, float]) -> float | None:
    nn = str(net_name or "").strip().lstrip("/")
    if nn in known_rails:
        return float(known_rails[nn])
    m = re.match(r"^\+?(\d+)[Vv](\d+)$", nn)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}")
    m2 = re.match(r"^\+?(\d+(?:\.\d+)?)[Vv]$", nn)
    if m2:
        return float(m2.group(1))
    return None


def _ref_prefix(ref: str) -> str:
    m = re.match(r"^([A-Za-z]+)", str(ref or "").strip())
    return m.group(1).upper() if m else ""


def _is_placeholder(val: Any) -> bool:
    return str(val if val is not None else "").strip().lower() in _PLACEHOLDERS


def _parse_netlist(netlist_path: Path) -> dict[str, Any]:
    root = ET.parse(netlist_path).getroot()
    comps: dict[str, dict[str, str]] = {}
    libpart_pins: dict[tuple[str, str], int] = {}
    libpart_pin_defs: dict[tuple[str, str], list[dict[str, str]]] = {}
    for lp in root.findall(".//libparts/libpart"):
        lkey = (str(lp.attrib.get("lib") or "").strip(), str(lp.attrib.get("part") or "").strip())
        if lkey[0] or lkey[1]:
            pins_el = lp.find("pins")
            if pins_el is not None:
                # Count unique physical pin numbers including properly marked no_connect pins
                pnums = {str(p.attrib.get("num") or "").strip() for p in pins_el.findall("pin") if str(p.attrib.get("num") or "").strip()}
                libpart_pins[lkey] = len(pnums)
                libpart_pin_defs[lkey] = [
                    {
                        "num": str(p.attrib.get("num") or "").strip(),
                        "name": str(p.attrib.get("name") or "").strip(),
                        "type": str(p.attrib.get("type") or "").strip(),
                    }
                    for p in pins_el.findall("pin")
                ]
    for c in root.findall(".//components/comp"):
        ref = str(c.attrib.get("ref") or "").strip()
        if not ref:
            continue
        ls = c.find("libsource")
        lkey = (str(ls.attrib.get("lib") or "").strip(), str(ls.attrib.get("part") or "").strip()) if ls is not None else ("", "")
        comps[ref] = {
            "ref": ref,
            "value": str(c.findtext("value") or "").strip(),
            "footprint": str(c.findtext("footprint") or "").strip(),
            "lib_pin_count": str(libpart_pins.get(lkey, 0)),
            "lib_key": f"{lkey[0]}::{lkey[1]}",
        }
    nets: dict[str, list[dict[str, str]]] = {}
    ref_pins: Counter[str] = Counter()
    ref_to_nets: dict[str, set[str]] = {}
    connected_pin_keys: set[tuple[str, str]] = set()
    for net in root.findall(".//nets/net"):
        raw_name = str(net.attrib.get("name") or "").strip()
        name = raw_name.lstrip("/")
        is_unconn = raw_name.lower().startswith("unconnected-")
        nodes: list[dict[str, str]] = []
        for n in net.findall("node"):
            nref = str(n.attrib.get("ref") or "").strip()
            npin = str(n.attrib.get("pin") or "").strip()
            nfn = str(n.attrib.get("pinfunction") or "").strip()
            if not nref:
                continue
            nodes.append({"ref": nref, "pin": npin, "pinfunction": nfn})
            ref_pins[nref] += 1
            ref_to_nets.setdefault(nref, set()).add(name)
            if not is_unconn:
                connected_pin_keys.add((nref, npin))
        nets[name] = nodes
    return {
        "comps": comps,
        "nets": nets,
        "ref_pins": ref_pins,
        "ref_to_nets": ref_to_nets,
        "libpart_pin_defs": libpart_pin_defs,
        "connected_pin_keys": connected_pin_keys,
    }


def check_compliance(
    workspace_dir: str | Path,
    checklist_rel: str = "docs/datasheet_checklist.json",
    netlist_rel: str = "reports/Board.net",
    *,
    plan_rel: str | None = None,
    strict_sources: bool = False,
) -> dict[str, Any]:
    ws = Path(workspace_dir).resolve()
    chk_path = (ws / checklist_rel) if not Path(checklist_rel).is_absolute() else Path(checklist_rel)
    net_path = (ws / netlist_rel) if not Path(netlist_rel).is_absolute() else Path(netlist_rel)
    errors: list[str] = []
    warnings: list[str] = []

    if not chk_path.is_file():
        return {"ok": False, "errors": [f"Missing datasheet checklist: {chk_path}"], "warnings": [], "counts": {}}
    if not net_path.is_file():
        return {"ok": False, "errors": [f"Missing KiCad XML netlist: {net_path}"], "warnings": [], "counts": {}}

    try:
        chk = json.loads(chk_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "errors": [f"Invalid JSON in {chk_path}: {exc}"], "warnings": [], "counts": {}}

    # 1. Datasheet entries & placeholder check
    ds_list = chk.get("datasheets") or []
    if not isinstance(ds_list, list) or not ds_list:
        errors.append("Checklist must declare at least one entry in 'datasheets'.")
    for ds in ds_list:
        if not isinstance(ds, dict):
            errors.append("Malformed entry in 'datasheets' (expected object).")
            continue
        for k in ("id", "file", "revision"):
            if _is_placeholder(ds.get(k)):
                errors.append(f"Datasheet entry {ds.get('id') or '?'} has blank/placeholder '{k}'.")
        if ds.get("revision_gap_note"):
            warnings.append(f"Datasheet revision gap ({ds.get('id')}): {ds['revision_gap_note']}")

    nl = _parse_netlist(net_path)
    comps = nl["comps"]
    nets = nl["nets"]
    ref_pins = nl["ref_pins"]
    ref_to_nets = nl["ref_to_nets"]
    known_rails: dict[str, float] = {
        str(k).lstrip("/"): float(v) for k, v in (chk.get("rails") or {}).items()
    }

    pfx_counts = Counter(_ref_prefix(r) for r in comps)

    def _net_has_prefix(net_name: str, pfx: str) -> bool:
        return any(_ref_prefix(n["ref"]) == pfx for n in nets.get(net_name, []))

    def _net_has_resistor_to_gnd(net_name: str) -> bool:
        for n in nets.get(net_name, []):
            rref = n["ref"]
            if _ref_prefix(rref) != "R":
                continue
            if any(rn.upper() in _PWR_RAILS for rn in ref_to_nets.get(rref, set())):
                return True
        return False

    def _net_has_resistor_to_supply(net_name: str) -> bool:
        for n in nets.get(net_name, []):
            rref = n["ref"]
            if _ref_prefix(rref) != "R":
                continue
            if any(_is_supply_net(rn, known_rails) for rn in ref_to_nets.get(rref, set()) if rn != net_name):
                return True
        return False

    def _pin_nets(ref: str, pin: str) -> list[str]:
        return [
            nn for nn, nodes in nets.items()
            if any(n["ref"] == ref and n["pin"] == pin for n in nodes)
        ]

    def _check_source_tag(obj: dict[str, Any], label: str) -> None:
        src = str(obj.get("source") or "pdf_cited").strip().lower()
        if src in ("missing_pdf", "inferred"):
            msg = f"{label} has source='{src}' (citation={obj.get('citation', '')!r})."
            if strict_sources:
                errors.append(msg)
            else:
                warnings.append(msg)

    def _check_strap_polarity(ref: str, pin: str, sname: str, target_level: str, matched_nets: list[str]) -> None:
        lvl = str(target_level or "").strip().lower()
        if lvl == "high":
            if not any(_net_has_resistor_to_supply(nn) for nn in matched_nets):
                errors.append(
                    f"IC {ref} strapping pin {ref}.{pin or '?'} ({sname}) MUST pull HIGH to a supply rail, "
                    f"but net(s) {matched_nets} have no pull-up resistor to supply."
                )
        elif lvl == "low":
            if not any(_net_has_resistor_to_gnd(nn) for nn in matched_nets):
                errors.append(
                    f"IC {ref} strapping pin {ref}.{pin or '?'} ({sname}) MUST pull LOW to GND, "
                    f"but net(s) {matched_nets} have no pull-down resistor to GND."
                )

    # 2. IC package / pin-count / external flash / strapping checks
    ics = chk.get("ics") or []
    for ic in ics:
        ref = str(ic.get("ref") or "").strip()
        if not ref:
            continue
        for k in ("mpn", "package"):
            if _is_placeholder(ic.get(k)):
                errors.append(f"IC {ref} has blank/placeholder '{k}' in checklist.")
        if ref not in comps:
            errors.append(f"Missing IC {ref} ({ic.get('mpn', '')}) in netlist.")
            continue
        min_pins = int(ic.get("min_pins") or 0)
        actual_pins = max(int(ref_pins.get(ref, 0)), int(comps[ref].get("lib_pin_count") or 0))
        if min_pins > 0 and actual_pins < min_pins:
            errors.append(
                f"IC {ref} ({ic.get('mpn', '')}) pin-count mismatch: netlist has {actual_pins} pin(s), "
                f"datasheet requires >= {min_pins} ({ic.get('package', '')})."
            )
        if ic.get("requires_external_flash"):
            flash_ref = str(ic.get("flash_ref") or "").strip()
            has_flash = (flash_ref in comps) if flash_ref else any(
                _ref_prefix(r) == "U" and _FLASH_RE.search(f"{c['value']} {c['footprint']}")
                for r, c in comps.items()
            )
            if not has_flash:
                errors.append(
                    f"IC {ref} ({ic.get('mpn', '')}) requires external NOR flash, but no flash IC was found in netlist."
                )
        for sp in ic.get("strapping_pins") or []:
            if sp.get("documented_nc"):
                continue
            _check_source_tag(sp, f"IC {ref} strapping pin {sp.get('name') or sp.get('pin')}")
            sname = str(sp.get("name") or "").strip().upper()
            spin = str(sp.get("pin") or "").strip()
            target_level = str(sp.get("target_level") or "").strip().lower()
            if not sp.get("require_pull") and not target_level:
                continue
            matched_nets = _pin_nets(ref, spin) if spin else []
            if not matched_nets and sname:
                matched_nets = [
                    nn for nn, nodes in nets.items()
                    if sname in nn.upper()
                    or any(n["ref"] == ref and sname in n["pinfunction"].upper() for n in nodes)
                ]
            if not matched_nets:
                errors.append(f"IC {ref} strapping pin '{sname or spin}' (require_pull=true) is missing from netlist.")
            else:
                if sp.get("require_pull") and not any(_net_has_prefix(nn, "R") for nn in matched_nets):
                    errors.append(f"IC {ref} floating strapping pin '{sname or spin}' has no external pull resistor (R*).")
                if target_level in ("high", "low"):
                    _check_strap_polarity(ref, spin, sname, target_level, matched_nets)
        # Verify exact boot-mode strap pin if declared (catches e.g. C5_BOOT on GPIO24 instead of GPIO28!)
        boot_pin = str(ic.get("boot_pin") or "").strip()
        if boot_pin:
            boot_nets = _pin_nets(ref, boot_pin)
            if not any("BOOT" in nn.upper() for nn in boot_nets):
                errors.append(
                    f"IC {ref} boot strap pin {ref}.{boot_pin} is NOT wired to a *BOOT* net (got {boot_nets})."
                )
        # Verify exact core/analog rail voltage net names if declared (catches 1V2 on a 1.1V VDD_HP pin!)
        for pin_match, want_rail in (ic.get("expected_rail_pins") or {}).items():
            pm_u = str(pin_match).upper()
            wr_u = str(want_rail).upper().lstrip("+")
            found_nets = [
                nn for nn, nodes in nets.items()
                if any(n["ref"] == ref and pm_u in n["pinfunction"].upper() for n in nodes)
            ]
            for nn in found_nets:
                if wr_u not in nn.upper():
                    errors.append(
                        f"IC {ref} rail '{pin_match}' connected to '{nn}', expected nominal '{want_rail}'."
                    )
        # v2: Verify exact power-pin voltage windows [min_v, max_v] (catches VDD_MIPI_DPHY on +1V8 vs 2.5V!)
        for pp in ic.get("power_pins") or []:
            _check_source_tag(pp, f"IC {ref} power pin {pp.get('name') or pp.get('pin')}")
            pnum = str(pp.get("pin") or "").strip()
            pname = str(pp.get("name") or "").strip()
            lo = float(pp.get("min_v", 0.0))
            hi = float(pp.get("max_v", 99.0))
            p_nets = _pin_nets(ref, pnum) if pnum else [
                nn for nn, nodes in nets.items()
                if any(n["ref"] == ref and pname.upper() in n["pinfunction"].upper() for n in nodes)
            ]
            if not p_nets:
                errors.append(f"IC {ref} power pin {ref}.{pnum or '?'} ({pname}) missing from netlist.")
                continue
            for nn in p_nets:
                v_actual = _resolve_rail_voltage(nn, known_rails)
                if v_actual is None:
                    warnings.append(f"IC {ref} power pin {ref}.{pnum or '?'} ({pname}) on '{nn}': unknown rail voltage.")
                elif not (lo <= v_actual <= hi):
                    errors.append(
                        f"IC {ref} power pin {ref}.{pnum or '?'} ({pname}) voltage OUT OF SPEC: "
                        f"connected to '{nn}' ({v_actual:.2f}V), datasheet requires [{lo:.2f}V, {hi:.2f}V]."
                    )
        # v2: Verify mode-select pin exact tie (catches TPS2116 MODE=GND instead of VIN1/VBUS_HS!)
        for mp in ic.get("mode_pins") or []:
            _check_source_tag(mp, f"IC {ref} mode pin {mp.get('name') or mp.get('pin')}")
            mpin = str(mp.get("pin") or "").strip()
            mname = str(mp.get("name") or "").strip()
            tie_list = [str(mp["tie_to"]).lstrip("/")] if mp.get("tie_to") else [str(x).lstrip("/") for x in (mp.get("tie_to_any") or [])]
            if not mpin or not tie_list:
                continue
            m_nets = _pin_nets(ref, mpin)
            if not any(mn in tie_list for mn in m_nets):
                errors.append(
                    f"IC {ref} mode pin {ref}.{mpin} ({mname}) MUST tie to {tie_list} "
                    f"({mp.get('truth_table_mode', '')}), but is wired to {m_nets}."
                )

    # 3. Connectors (pin count, USB-C CC1/CC2 Rd pull-downs, VBUS_DET divider)
    for conn in chk.get("connectors") or []:
        ref = str(conn.get("ref") or "").strip()
        if not ref:
            continue
        if ref not in comps:
            errors.append(f"Missing connector {ref} in netlist.")
            continue
        min_pins = int(conn.get("min_pins") or 0)
        actual_pins = max(int(ref_pins.get(ref, 0)), int(comps[ref].get("lib_pin_count") or 0))
        if min_pins > 0 and actual_pins < min_pins:
            errors.append(
                f"Connector {ref} pin-count mismatch: netlist has {actual_pins} pin(s), "
                f"datasheet requires >= {min_pins}."
            )
        if conn.get("require_cc_pulldowns"):
            for cc in ("CC1", "CC2"):
                cc_nets = [
                    nn for nn, nodes in nets.items()
                    if any(n["ref"] == ref and cc in n["pinfunction"].upper() for n in nodes)
                    or (ref.upper() in nn.upper() and cc in nn.upper())
                ]
                if not cc_nets:
                    errors.append(f"USB-C connector {ref} missing required {cc} pin/net.")
                elif not any(_net_has_resistor_to_gnd(nn) for nn in cc_nets):
                    errors.append(f"USB-C connector {ref} {cc} has no Rd pull-down resistor (R*) to GND.")
        if conn.get("require_center_tap_power"):
            for ct in ("TCT", "RCT"):
                ct_nets = [
                    nn for nn, nodes in nets.items()
                    if any(n["ref"] == ref and ct in n["pinfunction"].upper() for n in nodes)
                ]
                for nn in ct_nets:
                    powered = ("3V3" in nn.upper()) or any(
                        _ref_prefix(n["ref"]) == "L"
                        and any("3V3" in rn.upper() for rn in ref_to_nets.get(n["ref"], set()))
                        for n in nets.get(nn, [])
                    )
                    if not powered:
                        errors.append(
                            f"MagJack {ref} center-tap net '{nn}' ({ct}) is not powered from 3V3 (directly or via ferrite bead L*)."
                        )
        if conn.get("require_vbus_divider"):
            vbus_det_nets = [nn for nn in ref_to_nets.get(ref, set()) if "VBUS_DET" in nn.upper()]
            for nn in vbus_det_nets:
                if not _net_has_prefix(nn, "R"):
                    errors.append(
                        f"Connector {ref} net '{nn}' connects VBUS_DET without a resistor divider (R*) — overvoltage hazard."
                    )

    # 4. Switching regulators must connect to at least one inductor (L*)
    for sw_ref in chk.get("switching_regulators") or []:
        sr = str(sw_ref).strip()
        if sr not in comps:
            continue
        connected_non_gnd = [nn for nn in ref_to_nets.get(sr, set()) if nn.upper() not in _PWR_RAILS]
        has_l = any(_net_has_prefix(nn, "L") for nn in connected_non_gnd)
        if not has_l:
            errors.append(f"Switching regulator {sr} has no attached inductor (L*) in netlist.")

    # 5. Required bus pull-ups (I2C* & SDMMC*)
    bus_rules = chk.get("required_bus_pullups") or {}
    for pfx in list(bus_rules.get("i2c_prefixes") or []) + list(bus_rules.get("sdmmc_prefixes") or []):
        pu_nets = [nn for nn in nets if nn.upper().startswith(str(pfx).upper())]
        for nn in sorted(pu_nets):
            if not _net_has_prefix(nn, "R"):
                errors.append(f"Bus net '{nn}' (matches '{pfx}') has no pull-up resistor (R*).")

    # 6. Minimum placed passive counts (actual C*/R*/L* components, NOT BOM prose)
    for pfx, min_cnt in (chk.get("min_passives") or {}).items():
        pk = str(pfx).upper()
        actual = int(pfx_counts.get(pk, 0))
        if actual < int(min_cnt):
            errors.append(
                f"Placed passive count too low for '{pk}*': found {actual} component(s) in netlist, "
                f"checklist requires >= {int(min_cnt)}."
            )

    # 7. Reference board sanity ratio warning/error
    ref_base = chk.get("reference_baseline") or {}
    if isinstance(ref_base, dict) and isinstance(ref_base.get("counts"), dict):
        min_ratio = float(ref_base.get("min_ratio") or 0.5)
        bname = str(ref_base.get("name") or "reference board")
        for pk_raw, base_n in ref_base["counts"].items():
            pk = str(pk_raw).upper()
            base_i = int(base_n or 0)
            if base_i <= 0:
                continue
            actual = int(pfx_counts.get(pk, 0))
            if actual < base_i * min_ratio:
                warnings.append(
                    f"Low '{pk}*' count vs {bname}: {actual} vs {base_i} "
                    f"({round(100.0 * actual / base_i, 1)}% < {int(min_ratio * 100)}% baseline)."
                )

    # 7b. Validate footprint library names exist (catches bogus e.g. 'Device:C_0603_1608Metric'!)
    sys_fp_dir = Path("/usr/share/kicad/footprints")
    valid_fp_libs: set[str] = set()
    if sys_fp_dir.is_dir():
        for pd in sys_fp_dir.iterdir():
            if pd.is_dir() and pd.name.endswith(".pretty"):
                valid_fp_libs.add(pd.name[:-7])
    for tbl_cand in (ws / "schematics" / "fp-lib-table", ws / "fp-lib-table"):
        if tbl_cand.is_file():
            try:
                for m_lib in re.finditer(r'\(name\s+"([^"]+)"\)', tbl_cand.read_text(encoding="utf-8", errors="ignore")):
                    valid_fp_libs.add(m_lib.group(1))
            except Exception:
                pass
    if valid_fp_libs:
        bad_fp_by_lib: dict[str, list[str]] = {}
        for r, c in sorted(comps.items()):
            fp = str(c.get("footprint") or "").strip()
            if not fp:
                continue
            if ":" not in fp:
                warnings.append(f"Footprint '{fp}' on {r} omits KiCad library prefix ('Lib:Footprint').")
                continue
            flib, fname = fp.split(":", 1)
            if flib not in valid_fp_libs:
                bad_fp_by_lib.setdefault(flib, []).append(r)
            elif (sys_fp_dir / f"{flib}.pretty").is_dir() and not (sys_fp_dir / f"{flib}.pretty" / f"{fname}.kicad_mod").is_file():
                warnings.append(f"Footprint '{fp}' on {r} not found in {sys_fp_dir / f'{flib}.pretty'}.")
        for flib, refs in sorted(bad_fp_by_lib.items()):
            errors.append(
                f"Invalid/missing footprint library '{flib}' on {len(refs)} component(s) ({', '.join(refs[:8])}{'...' if len(refs) > 8 else ''}). "
                "Use real KiCad footprint libs (e.g. Resistor_SMD, Capacitor_SMD) or add to schematics/fp-lib-table."
            )

    # 8. v2 Formula checks: resistor dividers (FB / VBUS_DET / PR1)
    for dv in chk.get("dividers") or []:
        top_r = str(dv.get("top_r") or "").strip()
        bot_r = str(dv.get("bot_r") or "").strip()
        if top_r not in comps or bot_r not in comps:
            errors.append(f"Divider {dv.get('id') or f'{top_r}/{bot_r}'}: missing resistor(s) in netlist.")
            continue
        r_top = _parse_ohms(comps[top_r]["value"])
        r_bot = _parse_ohms(comps[bot_r]["value"])
        if not r_top or not r_bot or r_bot <= 0:
            errors.append(f"Divider {dv.get('id')}: unparseable resistor values ({comps[top_r]['value']!r}, {comps[bot_r]['value']!r}).")
            continue
        kind = str(dv.get("kind") or "").strip().lower()
        t_lo, t_hi = float(dv.get("target_min", 0.0)), float(dv.get("target_max", 99.0))
        if kind == "fb_vout":
            vout = float(dv.get("vref", 0.8)) * (1.0 + r_top / r_bot)
            if not (t_lo <= vout <= t_hi):
                errors.append(
                    f"Divider {dv.get('id')} ({top_r}={comps[top_r]['value']}, {bot_r}={comps[bot_r]['value']}): "
                    f"computed Vout={vout:.3f}V out of range [{t_lo:.3f}V, {t_hi:.3f}V]."
                )
        elif kind == "voltage_sense":
            vdet = float(dv.get("vin_max", 5.25)) * (r_bot / (r_top + r_bot))
            if not (t_lo <= vdet <= t_hi):
                errors.append(
                    f"Divider {dv.get('id')} ({top_r}={comps[top_r]['value']}, {bot_r}={comps[bot_r]['value']}): "
                    f"computed Vdet_max={vdet:.3f}V out of safe range [{t_lo:.3f}V, {t_hi:.3f}V] (at Vin_max={dv.get('vin_max', 5.25)}V)."
                )
        elif kind == "pr1_threshold":
            vsw = float(dv.get("vref", 1.0)) * ((r_top + r_bot) / r_bot)
            if not (t_lo <= vsw <= t_hi):
                errors.append(
                    f"Divider {dv.get('id')} ({top_r}/{bot_r}): computed switchover Vsw={vsw:.3f}V out of [{t_lo:.3f}V, {t_hi:.3f}V]."
                )

    # 9. v2 Formula checks: crystal load caps (CL1 = CL2 = 2 * (CL - Cstray))
    for xc in chk.get("crystal_calcs") or []:
        target_f = 2.0 * (float(xc.get("cl_pf", 12.0)) - float(xc.get("cstray_pf", 4.0))) * 1e-12
        tol = float(xc.get("tol_pct", 25.0)) / 100.0
        for cref in xc.get("caps") or []:
            if cref not in comps:
                errors.append(f"Crystal {xc.get('ref')} missing load capacitor {cref}.")
                continue
            cf = _parse_farads(comps[cref]["value"])
            if cf is None or target_f <= 0:
                errors.append(f"Crystal {xc.get('ref')} cap {cref} unparseable value {comps[cref]['value']!r}.")
            elif not (target_f * (1.0 - tol) <= cf <= target_f * (1.0 + tol)):
                errors.append(
                    f"Crystal {xc.get('ref')} load cap {cref}={comps[cref]['value']} outside "
                    f"datasheet formula 2*(CL-Cstray)={target_f * 1e12:.1f}pF ±{int(tol * 100)}%."
                )

    # 10. v2 Formula checks: RC reset delays (R * C * 1000 >= min_ms)
    for rc in chk.get("rc_delays") or []:
        rr, cr = str(rc.get("r_ref") or ""), str(rc.get("c_ref") or "")
        if rr not in comps or cr not in comps:
            errors.append(f"RC delay {rc.get('id')}: missing {rr} or {cr} in netlist.")
            continue
        rv, cv = _parse_ohms(comps[rr]["value"]), _parse_farads(comps[cr]["value"])
        if rv and cv:
            tau_ms = rv * cv * 1000.0
            min_ms = float(rc.get("min_ms", 0.0))
            if tau_ms < min_ms:
                errors.append(f"RC delay {rc.get('id')} ({rr}/{cr}): tau={tau_ms:.2f}ms < min {min_ms:.2f}ms.")

    # 11. v2 Formula checks: LED current limits
    for ll in chk.get("led_limits") or []:
        rr = str(ll.get("r_ref") or "")
        if rr not in comps:
            errors.append(f"LED limit {ll.get('id')}: missing resistor {rr} in netlist.")
            continue
        rv = _parse_ohms(comps[rr]["value"])
        if rv and rv > 0:
            i_ma = ((float(ll.get("v_sup", 3.3)) - float(ll.get("v_f", 2.0))) / rv) * 1000.0
            max_ma = float(ll.get("max_ma", 15.0))
            if i_ma > max_ma:
                errors.append(f"LED limit {ll.get('id')} ({rr}={comps[rr]['value']}): If={i_ma:.2f}mA > max {max_ma:.2f}mA.")

    # 12. v2 Coupled cross-pin / cross-part requirements (e.g. 25 MHz XTAL -> nINTSEL=0 -> LED2 cathode GND)
    for cr in chk.get("coupled_requirements") or []:
        if_ref = str(cr.get("if_ref") or "").strip()
        if_val = str(cr.get("if_value_contains") or "").strip().lower()
        if if_ref and (if_ref not in comps or (if_val and if_val not in comps[if_ref]["value"].lower())):
            continue
        for rs in cr.get("require_straps") or []:
            r_ref, r_pin, r_lvl = str(rs.get("ref") or ""), str(rs.get("pin") or ""), str(rs.get("target_level") or "")
            p_nets = _pin_nets(r_ref, r_pin)
            if not p_nets:
                errors.append(f"Coupled req {cr.get('id')}: {r_ref}.{r_pin} missing from netlist.")
            else:
                _check_strap_polarity(r_ref, r_pin, f"coupled:{cr.get('id')}", r_lvl, p_nets)
        for rp in cr.get("require_pin_nets") or []:
            r_ref, r_pin, want_net = str(rp.get("ref") or ""), str(rp.get("pin") or ""), str(rp.get("net") or "").lstrip("/")
            p_nets = _pin_nets(r_ref, r_pin)
            if want_net not in p_nets:
                errors.append(
                    f"Coupled req {cr.get('id')}: {r_ref}.{r_pin} MUST connect to '{want_net}', got {p_nets}."
                )

    # 13. v2.1 Permanent checks:
    # 13a. Scan ALL ICs for unconnected power / ground / FB_DCDC pins (catches U1.54 VDD_HP_1 & U1.78 FB_DCDC!)
    doc_nc: set[tuple[str, str]] = set()
    for ic in chk.get("ics") or []:
        iref = str(ic.get("ref") or "").strip()
        for entry in ic.get("documented_nc") or []:
            epin = str(entry.get("pin") if isinstance(entry, dict) else entry).strip()
            if iref and epin:
                doc_nc.add((iref, epin))
    lp_defs = nl.get("libpart_pin_defs") or {}
    conn_keys = nl.get("connected_pin_keys") or set()
    for r, c in sorted(comps.items()):
        if _ref_prefix(r) != "U":
            continue
        lk_raw = c.get("lib_key") or ""
        if "::" not in lk_raw:
            continue
        lk = tuple(lk_raw.split("::", 1))
        for pdef in lp_defs.get(lk) or []:
            pnum, pname, ptype = pdef["num"], pdef["name"], pdef["type"].lower()
            if (r, pnum) in conn_keys or (r, pnum) in doc_nc:
                continue
            if _POWER_PIN_RE.match(pname) or ptype == "power_in":
                errors.append(
                    f"UNCONNECTED POWER/REF PIN: {r}.{pnum} ({pname}, type={ptype}) is NC/floating — "
                    "wire to its datasheet rail or document justification in ic_specs `documented_nc`."
                )

    # 13b. 100% active IC coverage gate (when enabled via board_meta/checklist `require_all_ics: true`)
    if chk.get("require_all_ics"):
        spec_refs = {str(ic.get("ref") or "").strip() for ic in (chk.get("ics") or [])}
        missing_ic_specs = sorted(r for r in comps if _ref_prefix(r) == "U" and r not in spec_refs)
        if missing_ic_specs:
            errors.append(
                f"MISSING IC SPECS: {len(missing_ic_specs)} IC(s) in netlist lack docs/ic_specs entries: {missing_ic_specs}."
            )

    # 13c. Precision resistor tolerance checks (e.g. RBIAS 12.1k 1%, Ethernet 49.9R 1%, CC Rd 5.1k 1%)
    for pr in chk.get("precision_resistors") or []:
        rref = str(pr.get("ref") or "").strip()
        want_tol = str(pr.get("require_tolerance") or "1%").strip()
        if rref not in comps:
            errors.append(f"Precision resistor {rref} missing from netlist.")
            continue
        val_txt = comps[rref]["value"]
        if want_tol not in val_txt:
            errors.append(
                f"Precision resistor {rref} value '{val_txt}' missing required tolerance '{want_tol}' ({pr.get('reason', '')})."
            )

    # 13d. Connector-aware LED polarity checks (e.g. HR911105A Pin 9/12 Anode, Pin 10/11 Cathode)
    for lp in chk.get("led_polarity") or []:
        jref = str(lp.get("connector") or "").strip()
        anode_pin = str(lp.get("anode_pin") or "").strip()
        cathode_pin = str(lp.get("cathode_pin") or "").strip()
        mode = str(lp.get("mode") or "active_high").strip().lower()
        driver_ref = str(lp.get("driver_ref") or "").strip()
        driver_pin = str(lp.get("driver_pin") or "").strip()
        an_nets = _pin_nets(jref, anode_pin)
        ca_nets = _pin_nets(jref, cathode_pin)
        if mode == "active_high":
            if not any(_is_gnd_net(n) for n in ca_nets):
                errors.append(
                    f"LED POLARITY ERROR ({lp.get('id') or jref}): active-high cathode {jref}.{cathode_pin} "
                    f"MUST connect to GND (got {ca_nets})."
                )
            drv_nets = _pin_nets(driver_ref, driver_pin) if driver_ref and driver_pin else []
            via_r = any(
                _ref_prefix(nd["ref"]) == "R" and any(an in ref_to_nets.get(nd["ref"], set()) for an in an_nets)
                for dn in drv_nets for nd in nets.get(dn, [])
            )
            if driver_ref and driver_pin and not (via_r or any(an in drv_nets for an in an_nets)):
                errors.append(
                    f"LED POLARITY ERROR ({lp.get('id') or jref}): active-high anode {jref}.{anode_pin} ({an_nets}) "
                    f"must be driven by {driver_ref}.{driver_pin} ({drv_nets}) via resistor."
                )
        elif mode == "active_low":
            if not any(_is_supply_net(n, known_rails) for n in an_nets):
                errors.append(
                    f"LED POLARITY ERROR ({lp.get('id') or jref}): active-low anode {jref}.{anode_pin} "
                    f"MUST connect to supply rail (got {an_nets})."
                )

    # 13e. v2 Optional 100% Spec -> Task traceability check
    if plan_rel:
        ppath = (ws / plan_rel) if not Path(plan_rel).is_absolute() else Path(plan_rel)
        if ppath.is_file():
            try:
                plan_obj = json.loads(ppath.read_text(encoding="utf-8"))
                covered = json.dumps(plan_obj.get("tasks") or [])
                for sid in chk.get("required_spec_ids") or []:
                    if str(sid) not in covered:
                        errors.append(f"Uncovered datasheet spec_id '{sid}' — not assigned to any task in {ppath.name}.")
            except Exception as exc:
                warnings.append(f"Could not parse plan for spec coverage check: {exc}")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "counts": {
            "total_components": len(comps),
            "by_prefix": dict(sorted(pfx_counts.items())),
            "total_nets": len(nets),
        },
        "checklist": str(chk_path),
        "netlist": str(net_path),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify KiCad XML netlist against docs/datasheet_checklist.json")
    ap.add_argument("workspace_dir", help="Project workspace directory")
    ap.add_argument("--checklist", default="docs/datasheet_checklist.json")
    ap.add_argument("--netlist", default="reports/Board.net")
    ap.add_argument("--plan", default=None, help="Optional plan.json path to verify 100%% required_spec_ids coverage")
    ap.add_argument("--strict-sources", action="store_true", help="Fail on inferred/missing_pdf entries")
    ap.add_argument("--json", action="store_true", help="Emit JSON report")
    args = ap.parse_args(argv)
    res = check_compliance(
        args.workspace_dir, args.checklist, args.netlist,
        plan_rel=args.plan, strict_sources=args.strict_sources,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        status = "PASS" if res["ok"] else "FAIL"
        print(f"verify_datasheet_compliance {status}: {res['counts']} | errors={len(res['errors'])} warnings={len(res['warnings'])}")
        for e in res["errors"]:
            print(f"  ERROR: {e}", file=sys.stderr)
        for w in res["warnings"]:
            print(f"  WARN:  {w}", file=sys.stderr)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
