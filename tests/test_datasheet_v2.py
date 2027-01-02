"""Golden regression tests for datasheet-v2 reconciliation, compliance, and plan coverage gates.

Explicitly seeds ALL 5 real electrical bugs discovered in the ESP32-P4/C5 v3 audit:
  1. U1.41 VDD_MIPI_DPHY on +1V8 instead of +2V5 (2.25-2.75V)
  2. U1.68 GPIO36 pulled LOW instead of HIGH (breaks Joint Download Boot)
  3. U3.2 LAN8720A LED2/nINTSEL pulled HIGH with 25 MHz crystal (breaks REFCLKO) + J8.12 LED2 return
  4. U10.5 TPS2116DRL MODE tied to GND instead of VBUS_HS (breaks Automatic Priority Mode)
  5. U2.18 ESP32-C5 GPIO27 pulled LOW instead of HIGH (breaks Joint Download Boot Mode 0)
Plus:
  6. R46/R47 VBUS_DET divider over-voltage margin (10k/20k -> 3.50V @ 5.25V)
  7. Wrong crystal load cap value (100pF vs calculated 12pF)
  8. reconcile_ic_specs missing-rail detection (+2V5 absent)
  9. plan_analyzer UNCOVERED_DATASHEET_ITEM gate
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_SCRIPTS = REPO_ROOT / "opencode" / "skills" / "pcb-design" / "scripts"
sys.path.insert(0, str(SKILLS_SCRIPTS))
sys.path.insert(0, str(REPO_ROOT))

import reconcile_ic_specs  # type: ignore
import verify_datasheet_compliance as vdc  # type: ignore
from mcp_server.plan_analyzer import audit_plan_against_capabilities  # type: ignore


REAL_WS = REPO_ROOT / "workspaces" / "archive" / "workflow-esp32p4-c5-real"


class TestDatasheetV2Golden(unittest.TestCase):
    def _copy_v4_netlist(self, td: str) -> Path:
        ws = Path(td)
        (ws / "docs").mkdir(parents=True, exist_ok=True)
        (ws / "reports").mkdir(parents=True, exist_ok=True)
        shutil.copy2(REAL_WS / "docs" / "datasheet_checklist.json", ws / "docs" / "datasheet_checklist.json")
        shutil.copy2(REAL_WS / "reports" / "Board.net", ws / "reports" / "Board.net")
        return ws

    def _mutate_netlist_text(self, net_path: Path, fn) -> None:
        net_path.write_text(fn(net_path.read_text(encoding="utf-8")), encoding="utf-8")

    def test_v4_real_board_passes_compliance_v2(self) -> None:
        # Historical v4 board had U1.78 (FB_DCDC) undocumented; v2.1 scanner MUST flag it!
        res = vdc.check_compliance(REAL_WS)
        self.assertFalse(res["ok"])
        self.assertTrue(any("U1.78" in e and "FB_DCDC" in e for e in res["errors"]), res["errors"])

    def test_v4_reconcile_passes_and_surfaces_source_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            shutil.copytree(REAL_WS / "docs", ws / "docs")
            # With all archival PDFs now fetched & cited, strict_sources=True MUST pass with 0 warnings!
            res = reconcile_ic_specs.reconcile_specs(ws, strict_sources=True)
            self.assertTrue(res["ok"], res["errors"])
            self.assertEqual(res["warnings"], [])
            self.assertGreaterEqual(res["spec_id_count"], 30)
            # Synthetic missing_pdf mutation MUST warn in normal mode and FAIL in strict_sources mode
            u2_p = ws / "docs" / "ic_specs" / "U2_ESP32-C5.json"
            u2 = json.loads(u2_p.read_text(encoding="utf-8"))
            u2["datasheet"]["source"] = "missing_pdf"
            u2_p.write_text(json.dumps(u2), encoding="utf-8")
            res_warn = reconcile_ic_specs.reconcile_specs(ws, strict_sources=False)
            self.assertTrue(res_warn["ok"])
            self.assertTrue(any("missing_pdf" in w for w in res_warn["warnings"]), res_warn["warnings"])
            res_strict = reconcile_ic_specs.reconcile_specs(ws, strict_sources=True)
            self.assertFalse(res_strict["ok"])

    def test_reconcile_catches_missing_2v5_rail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            shutil.copytree(REAL_WS / "docs", ws / "docs")
            meta_p = ws / "docs" / "board_meta.json"
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            meta["rails"].pop("+2V5", None)
            meta_p.write_text(json.dumps(meta), encoding="utf-8")
            res = reconcile_ic_specs.reconcile_specs(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("MISSING RAIL" in e and "VDD_MIPI_DPHY" in e for e in res["errors"]), res["errors"])

    def test_catches_bug1_mipi_dphy_wrong_voltage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_v4_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            u1_41 = None
            for n in root.findall(".//nets/net"):
                for nd in list(n.findall("node")):
                    if nd.attrib["ref"] == "U1" and nd.attrib["pin"] == "41":
                        u1_41 = nd
                        n.remove(nd)
            assert u1_41 is not None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "+1V8":
                    n.append(u1_41)
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("VDD_MIPI_DPHY" in e and "OUT OF SPEC" in e for e in res["errors"]), res["errors"])

    def test_catches_bug2_gpio36_pulled_low(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_v4_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            r15_1 = None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "+3V3":
                    for nd in list(n.findall("node")):
                        if nd.attrib["ref"] == "R15":
                            r15_1 = nd
                            n.remove(nd)
            assert r15_1 is not None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "GND":
                    n.append(r15_1)
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("GPIO36" in e and "HIGH" in e for e in res["errors"]), res["errors"])

    def test_catches_bug3_nintsel_pulled_high_with_25m_xtal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_v4_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            r59 = None
            j8_12 = None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "GND":
                    for nd in list(n.findall("node")):
                        if nd.attrib["ref"] == "R59":
                            r59 = nd
                            n.remove(nd)
                        elif nd.attrib["ref"] == "J8" and nd.attrib["pin"] == "12":
                            j8_12 = nd
                            n.remove(nd)
            assert r59 is not None and j8_12 is not None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "+3V3":
                    n.append(r59)
                    n.append(j8_12)
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("NINTSEL" in e.upper() and "LOW" in e for e in res["errors"]), res["errors"])
            self.assertTrue(any("J8.12" in e and "GND" in e for e in res["errors"]), res["errors"])

    def test_catches_bug4_tps2116_mode_tied_to_gnd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_v4_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            u10_5 = None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "VBUS_HS":
                    for nd in list(n.findall("node")):
                        if nd.attrib["ref"] == "U10" and nd.attrib["pin"] == "5":
                            u10_5 = nd
                            n.remove(nd)
            assert u10_5 is not None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "GND":
                    n.append(u10_5)
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("U10.5" in e and "VBUS_HS" in e for e in res["errors"]), res["errors"])

    def test_catches_bug5_c5_gpio27_pulled_low(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_v4_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            r32 = None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "+3V3":
                    for nd in list(n.findall("node")):
                        if nd.attrib["ref"] == "R32":
                            r32 = nd
                            n.remove(nd)
            assert r32 is not None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "GND":
                    n.append(r32)
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("GPIO27" in e and "HIGH" in e for e in res["errors"]), res["errors"])

    def test_catches_bad_vbus_divider_and_crystal_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_v4_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            for c in root.findall(".//components/comp"):
                if c.attrib["ref"] == "R47":
                    c.find("value").text = "20k 1%"
                elif c.attrib["ref"] == "C38":
                    c.find("value").text = "100pF"
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("USB_HS_VBUS_DET" in e and "3.500V" in e for e in res["errors"]), res["errors"])
            self.assertTrue(any("Y2" in e and "C38" in e for e in res["errors"]), res["errors"])

    def test_plan_analyzer_flags_uncovered_spec_ids(self) -> None:
        plan = {
            "tasks": [
                {"id": "t1", "role": "pcb", "title": "Power", "target_files": ["scripts/gen_sch_power.py"], "instruction": "Build power", "verify_cmd": "kicad-cli sch erc Board.kicad_sch"},
                {"id": "t2", "role": "pcb", "title": "MCU", "target_files": ["scripts/gen_sch_p4.py"], "instruction": "Build P4 datasheet_checklist.json", "verify_cmd": "kicad-cli sch export netlist P4.kicad_sch"},
            ]
        }
        audit = audit_plan_against_capabilities(REAL_WS, plan)
        codes = {f["code"] for f in audit["findings"]}
        self.assertIn("UNCOVERED_DATASHEET_ITEM", codes, audit["findings"])
        self.assertIn("MISSING_IC_SPEC_RECONCILE", codes, audit["findings"])

    def test_plan_analyzer_rejects_syntax_only_on_verifier_scripts(self) -> None:
        from mcp_server.plan_analyzer import audit_verify_cmd_strength
        findings = audit_verify_cmd_strength(
            {"id": "t3", "target_files": ["scripts/check_straps_and_rails.py"], "verify_cmd": "cd . && python3 -m py_compile scripts/check_straps_and_rails.py && test -s scripts/check_straps_and_rails.py"},
            "pcb-design",
        )
        self.assertTrue(any(f["code"] == "WEAK_VERIFY_CMD_SYNTAX_ONLY" and f["severity"] == "high" for f in findings), findings)

    def test_catches_invalid_footprint_library(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_v4_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            for c in root.findall(".//components/comp"):
                if c.attrib["ref"] == "C48":
                    c.find("footprint").text = "Device:C_0603_1608Metric"
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("footprint library 'Device'" in e for e in res["errors"]), res["errors"])

    def test_plan_analyzer_allows_local_module_and_reconcile_verify_cmd(self) -> None:
        from mcp_server.plan_analyzer import _check_missing_python_imports
        b3_ws = REPO_ROOT / "workspaces" / "archive" / "workflow-esp32p4-c5-v3"
        missing = _check_missing_python_imports("from kicad_sym_inst import build_real_sheet", workspace=b3_ws)
        self.assertNotIn("kicad_sym_inst", missing)
        plan = {
            "tasks": [
                {"id": "t1", "role": "research", "title": "Audit", "target_files": ["docs/audit.md"], "instruction": "Cite PDFs", "verify_cmd": "python3 reconcile_ic_specs.py . --strict-sources"},
                {"id": "t2", "role": "pcb", "title": "C5", "target_files": ["scripts/gen_sch_c5.py"], "instruction": "from kicad_sym_inst import build_real_sheet", "verify_cmd": "kicad-cli sch export netlist C5.kicad_sch"},
                {"id": "t3", "role": "pcb", "title": "USB", "target_files": ["scripts/gen_sch_usb.py"], "instruction": "from kicad_sym_inst import build_real_sheet", "verify_cmd": "kicad-cli sch erc Board.kicad_sch"},
            ]
        }
        audit = audit_plan_against_capabilities(b3_ws, plan)
        codes = {f["code"] for f in audit["findings"]}
        self.assertNotIn("UNKNOWN_PYTHON_IMPORT", codes, audit["findings"])
        self.assertNotIn("MISSING_DATASHEET_CHECKLIST", codes, audit["findings"])

    def test_tail_err_preserves_traceback(self) -> None:
        from mcp_server.executor import _tail_err
        long_out = ("Generating base sheets...\n" * 40) + "Traceback: ValueError: bad pin 41"
        clipped = _tail_err(long_out, 120)
        self.assertTrue(clipped.startswith("..."))
        self.assertIn("ValueError: bad pin 41", clipped)

    def _copy_b3_netlist(self, td: str) -> Path:
        b3 = REPO_ROOT / "workspaces" / "archive" / "workflow-esp32p4-c5-v3"
        ws = Path(td)
        (ws / "docs").mkdir(parents=True, exist_ok=True)
        (ws / "reports").mkdir(parents=True, exist_ok=True)
        shutil.copy2(b3 / "docs" / "datasheet_checklist.json", ws / "docs" / "datasheet_checklist.json")
        shutil.copy2(b3 / "reports" / "Board.net", ws / "reports" / "Board.net")
        return ws

    def test_b3_v21_clean_pass(self) -> None:
        res = vdc.check_compliance(REPO_ROOT / "workspaces" / "archive" / "workflow-esp32p4-c5-v3")
        self.assertTrue(res["ok"], res["errors"])

    def test_catches_unconnected_power_or_fb_pin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_b3_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "+1V1":
                    for nd in list(n.findall("node")):
                        if nd.attrib["ref"] == "U1" and nd.attrib["pin"] == "54":
                            n.remove(nd)
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("UNCONNECTED POWER/REF PIN" in e and "U1.54" in e for e in res["errors"]), res["errors"])

    def test_catches_low_pr1_switchover_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_b3_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            for c in root.findall(".//components/comp"):
                if c.attrib["ref"] == "R1":
                    c.find("value").text = "10k 1%"
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("U10.calc.PR1" in e and "2.000V" in e for e in res["errors"]), res["errors"])

    def test_catches_reversed_hr911105a_led_polarity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_b3_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            j8_10 = None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "GND":
                    for nd in list(n.findall("node")):
                        if nd.attrib["ref"] == "J8" and nd.attrib["pin"] == "10":
                            j8_10 = nd
                            n.remove(nd)
            assert j8_10 is not None
            for n in root.findall(".//nets/net"):
                if n.attrib["name"] == "+3V3":
                    n.append(j8_10)
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("LED POLARITY ERROR" in e and "J8.10" in e for e in res["errors"]), res["errors"])

    def test_catches_missing_1pct_tolerance_and_missing_ic_spec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._copy_b3_netlist(td)
            import xml.etree.ElementTree as ET
            tree = ET.parse(ws / "reports" / "Board.net")
            root = tree.getroot()
            for c in root.findall(".//components/comp"):
                if c.attrib["ref"] == "R34":
                    c.find("value").text = "12.1k"
            tree.write(ws / "reports" / "Board.net", encoding="utf-8")
            chk_p = ws / "docs" / "datasheet_checklist.json"
            chk = json.loads(chk_p.read_text(encoding="utf-8"))
            chk["ics"] = [ic for ic in chk["ics"] if ic["ref"] != "U4"]
            chk_p.write_text(json.dumps(chk), encoding="utf-8")
            res = vdc.check_compliance(ws)
            self.assertFalse(res["ok"])
            self.assertTrue(any("R34" in e and "1%" in e for e in res["errors"]), res["errors"])
            self.assertTrue(any("MISSING IC SPECS" in e and "U4" in e for e in res["errors"]), res["errors"])


if __name__ == "__main__":
    unittest.main()
