#!/usr/bin/env python3
"""Verify a KiCad 9 PCB against docs/pcb_rules.json (schema: pcb-rules-v1)
and optional reports/pcb_drc.json.

Checks:
  1. Stackup copper layer count & layer roles
  2. Required power/GND copper planes exist on assigned layers
  3. Differential pair routed length, intra-pair skew, and via budget
  4. High-speed single-ended bus routed length & skew
  5. Critical P0 local loop presence & length ceiling
  6. DRC gate thresholds (courtyard overlaps, edge clearance, shorts, crossings)
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path


def parse_pcb_sexpr(pcb_path: Path) -> dict:
    txt = pcb_path.read_text(encoding="utf-8", errors="ignore")
    # Copper layer count from (layers ...)
    layers_m = re.search(r"\(layers\s+(.*?)\n\s*\)", txt, re.DOTALL)
    cu_layers: list[str] = []
    if layers_m:
        for lm in re.finditer(r'\(\s*\d+\s+"([^"]+)"\s+(signal|power|mixed)', layers_m.group(1)):
            cu_layers.append(lm.group(1))

    # Net id -> name
    net_names: dict[int, str] = {}
    for nm in re.finditer(r'\(net\s+(\d+)\s+"([^"]*)"\)', txt):
        net_names[int(nm.group(1))] = nm.group(2)

    # Segments: (segment (start x y) (end x y) (width w) (layer "L") (net id) ...)
    net_len_mm: dict[str, float] = defaultdict(float)
    net_layers: dict[str, set[str]] = defaultdict(set)
    net_widths: dict[str, set[float]] = defaultdict(set)
    for sm in re.finditer(
        r'\(segment\s+\(start\s+([-\d.]+)\s+([-\d.]+)\)\s+\(end\s+([-\d.]+)\s+([-\d.]+)\)\s+'
        r'\(width\s+([-\d.]+)\)\s+\(layer\s+"([^"]+)"\)\s+\(net\s+(\d+)\)',
        txt,
    ):
        x1, y1, x2, y2 = float(sm.group(1)), float(sm.group(2)), float(sm.group(3)), float(sm.group(4))
        w = float(sm.group(5))
        lay = sm.group(6)
        nn = net_names.get(int(sm.group(7)), "")
        if not nn:
            continue
        net_len_mm[nn] += math.hypot(x2 - x1, y2 - y1)
        net_layers[nn].add(lay)
        net_widths[nn].add(round(w, 3))

    # Vias
    net_vias: dict[str, int] = defaultdict(int)
    for vm in re.finditer(r'\(via\b.*?\(net\s+(\d+)\)', txt, re.DOTALL):
        nn = net_names.get(int(vm.group(1)), "")
        if nn:
            net_vias[nn] += 1

    # Zones (layer, net_name)
    zones: list[dict] = []
    for zm in re.finditer(r'\(zone\s+\(net\s+(\d+)\)\s+\(net_name\s+"([^"]*)"\)\s+\(layer\s+"([^"]+)"\)', txt):
        zones.append({"net": zm.group(2), "layer": zm.group(3)})

    # Footprints count (exclude mounting holes H*)
    fp_refs = re.findall(r'\(property\s+"Reference"\s+"([^"]+)"', txt)
    comp_refs = sorted({r for r in fp_refs if r and not re.match(r"^H\d+$", r)})

    return {
        "cu_layers": cu_layers,
        "net_names": set(net_names.values()),
        "net_len_mm": dict(net_len_mm),
        "net_layers": {k: sorted(v) for k, v in net_layers.items()},
        "net_widths": {k: sorted(v) for k, v in net_widths.items()},
        "net_vias": dict(net_vias),
        "zones": zones,
        "comp_refs": comp_refs,
    }


def _match_layer(actual: str, want: str) -> bool:
    return actual == want or actual.startswith(want + "_") or actual.startswith(want + ".")


def verify(ws: Path) -> tuple[bool, dict]:
    rules_path = ws / "docs" / "pcb_rules.json"
    pcb_path = ws / "schematics" / "Board.kicad_pcb"
    drc_path = ws / "reports" / "pcb_drc.json"
    errors: list[str] = []
    warnings: list[str] = []

    if not rules_path.is_file():
        return False, {"errors": [f"Missing {rules_path}"], "warnings": []}
    if not pcb_path.is_file():
        return False, {"errors": [f"Missing {pcb_path}"], "warnings": []}

    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    pcb = parse_pcb_sexpr(pcb_path)
    imp = rules.get("impedance_profiles") or {}

    # 1. Stackup copper layers
    want_layers = [s["layer"] for s in (rules.get("stackup") or [])]
    if want_layers and len(pcb["cu_layers"]) != len(want_layers):
        errors.append(f"Copper layer count mismatch: board={len(pcb['cu_layers'])} ({pcb['cu_layers']}) vs rules={len(want_layers)} ({want_layers})")

    # 2. Power/GND planes
    plane_report = []
    for pl in rules.get("power_planes") or []:
        lay, net = pl["layer"], pl["net"]
        found = any(z["net"] == net and _match_layer(z["layer"], lay) for z in pcb["zones"])
        plane_report.append({"layer": lay, "net": net, "present": found})
        if pl.get("required", True) and not found:
            errors.append(f"Missing required copper plane: {net} on {lay}")

    # 3. Critical P0 local loops
    p0_report = []
    for lp in rules.get("critical_local_loops") or []:
        max_len = float(lp.get("max_length_mm") or 999.0)
        for nn in lp.get("nets") or []:
            ln = round(pcb["net_len_mm"].get(nn, 0.0), 2)
            vias = pcb["net_vias"].get(nn, 0)
            ok = ln > 0.05 and ln <= max_len
            p0_report.append({"loop": lp["name"], "net": nn, "len_mm": ln, "max_mm": max_len, "vias": vias, "ok": ok})
            if ln <= 0.05:
                warnings.append(f"P0 loop {lp['name']}.{nn} not routed yet (len={ln} mm)")
            elif ln > max_len:
                warnings.append(f"P0 loop {lp['name']}.{nn} exceeds max length: {ln} > {max_len} mm")

    # 4. Differential pairs (length + intra-pair skew + via budget)
    diff_report = []
    for dp in rules.get("diff_pairs") or []:
        prof = imp.get(dp.get("profile") or "") or {}
        pn = dp.get("p_net") or dp.get("net_p")
        nn = dp.get("n_net") or dp.get("net_n")
        pl_mm = round(pcb["net_len_mm"].get(pn, 0.0), 3)
        nl_mm = round(pcb["net_len_mm"].get(nn, 0.0), 3)
        skew = round(abs(pl_mm - nl_mm), 3)
        max_skew = float(dp.get("max_intra_skew_mm") or prof.get("max_intra_skew_mm") or 0.5)
        max_len = float(prof.get("max_length_mm") or 100.0)
        max_vias = int(prof.get("max_vias") or 4)
        pv, nv = pcb["net_vias"].get(pn, 0), pcb["net_vias"].get(nn, 0)
        routed = pl_mm > 0.05 and nl_mm > 0.05
        ok = routed and skew <= max_skew and max(pl_mm, nl_mm) <= max_len and max(pv, nv) <= max_vias
        diff_report.append({
            "name": dp["name"],
            "profile": dp.get("profile"),
            "target_ohm": prof.get("target_ohm"),
            "p_net": pn, "p_len_mm": pl_mm, "p_vias": pv,
            "n_net": nn, "n_len_mm": nl_mm, "n_vias": nv,
            "intra_skew_mm": skew, "max_intra_skew_mm": max_skew,
            "ok": ok,
        })
        if not routed:
            warnings.append(f"Diff pair {dp['name']} ({pn}/{nn}) incomplete: P={pl_mm}mm N={nl_mm}mm")
        else:
            if skew > max_skew:
                warnings.append(f"Diff pair {dp['name']} skew {skew} mm > {max_skew} mm (P={pl_mm}, N={nl_mm})")
            if max(pl_mm, nl_mm) > max_len:
                warnings.append(f"Diff pair {dp['name']} length {max(pl_mm, nl_mm)} mm > {max_len} mm")
            if max(pv, nv) > max_vias:
                warnings.append(f"Diff pair {dp['name']} vias {max(pv, nv)} > {max_vias}")

    # 5. Single-ended high-speed buses
    bus_report = []
    for bus in rules.get("single_ended_buses") or []:
        prof = imp.get(bus.get("profile") or "") or {}
        lens = {nn: round(pcb["net_len_mm"].get(nn, 0.0), 2) for nn in (bus.get("nets") or [])}
        routed_vals = [v for v in lens.values() if v > 0.05]
        skew = round(max(routed_vals) - min(routed_vals), 2) if len(routed_vals) >= 2 else 0.0
        max_skew = float(bus.get("max_skew_mm") or 10.0)
        bus_report.append({
            "name": bus["name"],
            "routed_count": len(routed_vals),
            "total_count": len(lens),
            "lengths_mm": lens,
            "bus_skew_mm": skew,
            "max_skew_mm": max_skew,
        })
        if len(routed_vals) < len(lens):
            warnings.append(f"Bus {bus['name']}: {len(routed_vals)}/{len(lens)} nets routed")
        elif skew > max_skew:
            warnings.append(f"Bus {bus['name']} skew {skew} mm > {max_skew} mm")

    # 6. DRC gates
    drc_summary = {}
    if drc_path.is_file():
        drc = json.loads(drc_path.read_text(encoding="utf-8"))
        vs = drc.get("violations") or []
        by_type: dict[str, int] = defaultdict(int)
        for v in vs:
            if v.get("severity") == "error":
                by_type[v.get("type", "unknown")] += 1
        drc_summary = {
            "total_violations": len(vs),
            "errors": sum(1 for v in vs if v.get("severity") == "error"),
            "warnings": sum(1 for v in vs if v.get("severity") == "warning"),
            "unconnected_items": len(drc.get("unconnected_items") or []),
            "errors_by_type": dict(sorted(by_type.items())),
        }
        gates = rules.get("drc_gates") or {}
        for gkey, dtype in (
            ("max_courtyard_overlaps", "courtyards_overlap"),
            ("max_copper_edge_errors", "copper_edge_clearance"),
            ("max_shorting_errors", "shorting_items"),
            ("max_tracks_crossing", "tracks_crossing"),
        ):
            if gkey in gates:
                got = by_type.get(dtype, 0)
                lim = int(gates[gkey])
                if got > lim:
                    errors.append(f"DRC gate {dtype}: {got} > max {lim}")
    else:
        warnings.append(f"No DRC report found at {drc_path}")

    routed_nets_count = sum(1 for v in pcb["net_len_mm"].values() if v > 0.05)
    summary = {
        "ok": len(errors) == 0,
        "components": len(pcb["comp_refs"]),
        "cu_layers": pcb["cu_layers"],
        "routed_nets_with_tracks": routed_nets_count,
        "gnd_vias": pcb["net_vias"].get("GND", 0),
        "total_vias": sum(pcb["net_vias"].values()),
        "plane_report": plane_report,
        "p0_report": p0_report,
        "diff_pair_report": diff_report,
        "bus_report": bus_report,
        "drc": drc_summary,
        "errors": errors,
        "warnings": warnings,
    }
    return len(errors) == 0, summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("workspace", nargs="?", default=".")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()
    ws = Path(args.workspace).resolve()
    ok, summary = verify(ws)
    if args.json_out:
        out_p = Path(args.json_out)
        if not out_p.is_absolute():
            out_p = ws / out_p
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    tag = "PASS" if ok else "FAIL"
    print(
        f"verify_pcb_compliance {tag}: comps={summary.get('components')} "
        f"layers={len(summary.get('cu_layers', []))} routed_nets={summary.get('routed_nets_with_tracks')} "
        f"vias={summary.get('total_vias')} (GND={summary.get('gnd_vias')}) "
        f"errors={len(summary['errors'])} warnings={len(summary['warnings'])}"
    )
    for e in summary["errors"]:
        print(f"  ERROR: {e}")
    for w in summary["warnings"][:15]:
        print(f"  WARN:  {w}")
    if len(summary["warnings"]) > 15:
        print(f"  ... (+{len(summary['warnings']) - 15} more warnings)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
