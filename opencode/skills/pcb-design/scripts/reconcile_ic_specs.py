#!/usr/bin/env python3
"""Deterministic per-IC datasheet spec merger & conflict engine (Python 3 stdlib only).

Merges `docs/ic_specs/*.json` (plus optional `docs/board_rails.json`) into
`docs/datasheet_checklist.json` (`schema: "datasheet-checklist-v2"`), enforcing:
  1. All 10 mandatory IC component categories exist (concrete items or `not_required: true` + `citation`).
  2. Every `power_pins[]` `[min_v, max_v]` requirement has a matching declared board rail (no missing 2.5V rail!).
  3. No contradictory `strapping_pins[]` polarities (`high` vs `low`) exist for the same `(ref, pin)`.
  4. No `source: "missing_pdf"` or `"inferred"` items pass silently (warnings; errors under `--strict-sources`).
  5. Collects every requirement `id` into `required_spec_ids[]` for 100% Spec -> Task -> Netlist traceability.

Usage:
  python3 reconcile_ic_specs.py <workspace_dir> [--ic-specs-dir docs/ic_specs] [--out docs/datasheet_checklist.json] [--strict-sources]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

MANDATORY_SECTIONS = (
    "power_on_sequencing",
    "operating_modes",
    "logical_digital",
    "analog_reference",
    "oscillator_clock",
    "resistor_networks",
    "capacitors",
    "filters_emc_protection",
    "peripherals",
    "validation_layout",
)

_PLACEHOLDERS = {"", "tbd", "todo", "n/a", "na", "?", "-", "xxx", "placeholder"}


def _is_placeholder(val: Any) -> bool:
    return str(val if val is not None else "").strip().lower() in _PLACEHOLDERS


def reconcile_specs(
    workspace_dir: str | Path,
    ic_specs_dir_rel: str = "docs/ic_specs",
    out_rel: str = "docs/datasheet_checklist.json",
    *,
    strict_sources: bool = False,
) -> dict[str, Any]:
    ws = Path(workspace_dir).resolve()
    spec_dir = ws / ic_specs_dir_rel
    out_path = ws / out_rel
    errors: list[str] = []
    warnings: list[str] = []

    if not spec_dir.is_dir():
        return {"ok": False, "errors": [f"Missing ic_specs directory: {spec_dir}"], "warnings": []}

    spec_files = sorted(spec_dir.glob("*.json"))
    if not spec_files:
        return {"ok": False, "errors": [f"No per-IC JSON spec files found in {spec_dir}"], "warnings": []}

    # Load optional board-level metadata (`docs/board_meta.json` or fallback existing checklist)
    board_meta_path = ws / "docs" / "board_meta.json"
    board_meta: dict[str, Any] = {}
    if board_meta_path.is_file():
        board_meta = json.loads(board_meta_path.read_text(encoding="utf-8"))
    elif out_path.is_file():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            for k in ("board", "rails", "reference_baseline", "connectors", "switching_regulators", "required_bus_pullups", "min_passives"):
                if k in prev:
                    board_meta[k] = prev[k]
        except Exception:
            pass

    rails: dict[str, float] = {str(k): float(v) for k, v in (board_meta.get("rails") or {}).items()}
    datasheets_by_id: dict[str, dict[str, Any]] = {}
    ics: list[dict[str, Any]] = []
    dividers: list[dict[str, Any]] = []
    crystal_calcs: list[dict[str, Any]] = []
    rc_delays: list[dict[str, Any]] = []
    led_limits: list[dict[str, Any]] = []
    precision_resistors: list[dict[str, Any]] = []
    led_polarity: list[dict[str, Any]] = []
    coupled_requirements: list[dict[str, Any]] = []
    required_spec_ids: list[str] = []
    seen_spec_ids: set[str] = set()
    strap_polarity_seen: dict[tuple[str, str], str] = {}

    def _add_spec_id(sid: str, label: str) -> None:
        s = str(sid or "").strip()
        if not s:
            warnings.append(f"Missing stable 'id' on {label}.")
            return
        if s in seen_spec_ids:
            errors.append(f"Duplicate spec id '{s}' across ic_specs.")
            return
        seen_spec_ids.add(s)
        required_spec_ids.append(s)

    def _check_source(obj: dict[str, Any], label: str) -> None:
        src = str(obj.get("source") or "pdf_cited").strip().lower()
        if src in ("missing_pdf", "inferred"):
            msg = f"{label} marked source='{src}' (citation={obj.get('citation', '')!r}) — requires user sign-off or PDF fetch."
            if strict_sources:
                errors.append(msg)
            else:
                warnings.append(msg)

    for sf in spec_files:
        try:
            sp = json.loads(sf.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"Invalid JSON in {sf.name}: {exc}")
            continue

        ref = str(sp.get("ref") or "").strip()
        mpn = str(sp.get("mpn") or "").strip()
        if _is_placeholder(ref) or _is_placeholder(mpn):
            errors.append(f"{sf.name}: missing/placeholder 'ref' or 'mpn'.")
            continue

        # 1. Check all 10 mandatory sections
        secs = sp.get("sections") or {}
        if not isinstance(secs, dict):
            errors.append(f"{ref} ({sf.name}): missing 'sections' object.")
        else:
            for sec_name in MANDATORY_SECTIONS:
                if sec_name not in secs:
                    errors.append(f"{ref} ({sf.name}): missing mandatory category section '{sec_name}'.")
                else:
                    sval = secs[sec_name]
                    if isinstance(sval, dict) and sval.get("not_required") and _is_placeholder(sval.get("citation")):
                        errors.append(f"{ref} ({sf.name}): section '{sec_name}' marked not_required without citation.")

        # 2. Collect datasheet record
        ds = sp.get("datasheet")
        if isinstance(ds, dict) and ds.get("id"):
            ds_id = str(ds["id"])
            _check_source(ds, f"Datasheet '{ds_id}' ({ref})")
            if ds.get("revision_gap_note"):
                warnings.append(f"Datasheet revision gap ({ds_id}): {ds['revision_gap_note']}")
            datasheets_by_id[ds_id] = {
                k: v for k, v in ds.items() if k != "source" or v
            }
        else:
            errors.append(f"{ref} ({sf.name}): missing 'datasheet' metadata object.")

        # 3. Validate power pins against declared board rails
        for pp in sp.get("power_pins") or []:
            _add_spec_id(pp.get("id"), f"{ref}.power.{pp.get('name')}")
            _check_source(pp, f"{ref}.{pp.get('name')} power pin")
            lo, hi = float(pp.get("min_v", 0.0)), float(pp.get("max_v", 99.0))
            if rails:
                matched = [rn for rn, rv in rails.items() if lo <= rv <= hi]
                if not matched:
                    errors.append(
                        f"MISSING RAIL for {ref}.{pp.get('pin')} ({pp.get('name')}): "
                        f"datasheet requires [{lo}V, {hi}V] (nom {pp.get('nom_v')}V), "
                        f"but declared board rails are {rails}."
                    )

        # 4. Validate strapping pin polarity consistency
        for st in sp.get("strapping_pins") or []:
            _add_spec_id(st.get("id"), f"{ref}.strap.{st.get('name')}")
            _check_source(st, f"{ref}.{st.get('name')} strapping pin")
            lvl = str(st.get("target_level") or "").strip().lower()
            pin_k = str(st.get("pin") or st.get("name") or "").strip()
            if lvl in ("high", "low") and pin_k:
                prev = strap_polarity_seen.get((ref, pin_k))
                if prev and prev != lvl:
                    errors.append(f"Conflicting strap polarity on {ref}.{pin_k}: '{prev}' vs '{lvl}'.")
                strap_polarity_seen[(ref, pin_k)] = lvl

        # 5. Mode pins & calculations
        for mp in sp.get("mode_pins") or []:
            _add_spec_id(mp.get("id"), f"{ref}.mode.{mp.get('name')}")
            _check_source(mp, f"{ref}.{mp.get('name')} mode pin")
        for dv in sp.get("dividers") or []:
            _add_spec_id(dv.get("id"), f"{ref}.divider.{dv.get('top_r')}/{dv.get('bot_r')}")
            dividers.append(dv)
        for xc in sp.get("crystal_calcs") or []:
            _add_spec_id(xc.get("id"), f"{ref}.xtal.{xc.get('ref')}")
            crystal_calcs.append(xc)
        for rc in sp.get("rc_delays") or []:
            _add_spec_id(rc.get("id"), f"{ref}.rc.{rc.get('r_ref')}/{rc.get('c_ref')}")
            rc_delays.append(rc)
        for ll in sp.get("led_limits") or []:
            _add_spec_id(ll.get("id"), f"{ref}.led.{ll.get('r_ref')}")
            led_limits.append(ll)
        for cr in sp.get("coupled_requirements") or []:
            _add_spec_id(cr.get("id"), f"{ref}.coupled")
            coupled_requirements.append(cr)
        for pr in sp.get("precision_resistors") or []:
            _add_spec_id(pr.get("id"), f"{ref}.prec.{pr.get('ref')}")
            precision_resistors.append(pr)
        for lp in sp.get("led_polarity") or []:
            _add_spec_id(lp.get("id"), f"{ref}.ledpol.{lp.get('connector')}")
            led_polarity.append(lp)

        # Build merged IC entry (clean subset consumed by verify_datasheet_compliance.py v2)
        ic_entry: dict[str, Any] = {
            "ref": ref,
            "mpn": mpn,
            "symbol": sp.get("symbol") or "",
            "package": sp.get("package") or "",
            "min_pins": int(sp.get("min_pins") or 0),
        }
        for opt_k in (
            "requires_external_flash", "flash_ref", "boot_pin",
            "expected_rail_pins", "power_pins", "strapping_pins", "mode_pins", "documented_nc",
        ):
            if opt_k in sp:
                ic_entry[opt_k] = sp[opt_k]
        ics.append(ic_entry)

    merged: dict[str, Any] = {
        "schema": "datasheet-checklist-v2",
        "board": board_meta.get("board") or ws.name,
        "require_all_ics": bool(board_meta.get("require_all_ics", False)),
        "rails": rails,
        "datasheets": list(datasheets_by_id.values()),
        "reference_baseline": board_meta.get("reference_baseline") or {},
        "ics": ics,
        "connectors": board_meta.get("connectors") or [],
        "switching_regulators": board_meta.get("switching_regulators") or [],
        "required_bus_pullups": board_meta.get("required_bus_pullups") or {},
        "min_passives": board_meta.get("min_passives") or {},
        "dividers": dividers,
        "crystal_calcs": crystal_calcs,
        "rc_delays": rc_delays,
        "led_limits": led_limits,
        "precision_resistors": precision_resistors,
        "led_polarity": led_polarity,
        "coupled_requirements": coupled_requirements,
        "required_spec_ids": required_spec_ids,
    }

    if not errors:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "ic_count": len(ics),
        "spec_id_count": len(required_spec_ids),
        "out": str(out_path),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Merge docs/ic_specs/*.json into datasheet_checklist.json (v2)")
    ap.add_argument("workspace_dir", help="Project workspace directory")
    ap.add_argument("--ic-specs-dir", default="docs/ic_specs")
    ap.add_argument("--out", default="docs/datasheet_checklist.json")
    ap.add_argument("--strict-sources", action="store_true", help="Fail on inferred or missing_pdf entries")
    args = ap.parse_args(argv)
    res = reconcile_specs(args.workspace_dir, args.ic_specs_dir, args.out, strict_sources=args.strict_sources)
    status = "PASS" if res["ok"] else "FAIL"
    print(f"reconcile_ic_specs {status}: ics={res.get('ic_count', 0)} spec_ids={res.get('spec_id_count', 0)} errors={len(res['errors'])} warnings={len(res['warnings'])}")
    for e in res["errors"]:
        print(f"  ERROR: {e}", file=sys.stderr)
    for w in res["warnings"]:
        print(f"  WARN:  {w}", file=sys.stderr)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
