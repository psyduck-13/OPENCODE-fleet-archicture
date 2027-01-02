"""Unit tests for non-destructive plan updates, revisions, lineage, and guards."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mcp_server.planner import (
    PlanOverwriteGuardError,
    PlanStore,
    compute_phase_gate_status,
    compute_plan_counts,
    is_archived_task,
)


def _seed_plan(ws: Path) -> PlanStore:
    store = PlanStore(ws)
    store.save_plan(
        title="Test Buck-Boost Plan",
        summary="Initial schematic plan",
        phases=[
            {"id": "p1", "title": "Spec & Math", "gate_check_ids": ["chk_t1"]},
            {"id": "p2", "title": "Schematic", "gate_check_ids": ["chk_t2", "chk_t3"]},
        ],
        tasks=[
            {
                "id": "t1",
                "title": "IC Specs",
                "instruction": "Read TPS552892 PDF",
                "phase_id": "p1",
                "role": "research",
                "target_files": ["docs/spec.json"],
                "verify_cmd": "echo ok",
                "assigned_endpoints": ["nemotron"],
            },
            {
                "id": "t2",
                "title": "Power Sheet",
                "instruction": "Build power schematic",
                "phase_id": "p2",
                "role": "pcb",
                "depends_on": ["t1"],
                "target_files": ["schematics/Power.kicad_sch"],
                "verify_cmd": "echo ok",
                "assigned_endpoints": ["nemotron"],
            },
            {
                "id": "t3",
                "title": "Assemble Top",
                "instruction": "Assemble top sheet",
                "phase_id": "p2",
                "role": "pcb",
                "depends_on": ["t2"],
                "target_files": ["schematics/Top.kicad_sch"],
                "verify_cmd": "echo ok",
                "assigned_endpoints": ["nemotron"],
            },
        ],
        checklist=[
            {"id": "chk_t1", "task_id": "t1", "phase_id": "p1", "description": "Check t1"},
            {"id": "chk_t2", "task_id": "t2", "phase_id": "p2", "description": "Check t2"},
            {"id": "chk_t3", "task_id": "t3", "phase_id": "p2", "description": "Check t3"},
        ],
    )
    store.update_task("t1", status="passed", attempts=1)
    store.update_task("t2", status="passed", attempts=1)
    store.update_task("t3", status="passed", attempts=1)
    store.update_checklist_item("chk_t1", "passed", "ok")
    store.update_checklist_item("chk_t2", "passed", "ok")
    store.update_checklist_item("chk_t3", "passed", "ok")
    return store


class TestPlanRevisionsAndDeltaOps(unittest.TestCase):
    def test_save_plan_guard_refuses_silent_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = _seed_plan(Path(td))
            with self.assertRaises(PlanOverwriteGuardError) as ctx:
                store.save_plan(
                    title="Wiped Plan",
                    summary="oops",
                    tasks=[{"id": "x1", "title": "New only"}],
                    checklist=[],
                )
            self.assertEqual(ctx.exception.counts["active_passed"], 3)
            # Original work stays untouched
            cur = store.load_plan()
            self.assertEqual(len(cur["tasks"]), 3)
            self.assertEqual(cur["tasks"][0]["status"], "passed")

    def test_overwrite_mode_backs_up_old_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = _seed_plan(Path(td))
            store.save_plan(
                title="Fresh Plan",
                summary="explicit reset",
                tasks=[{"id": "x1", "title": "New only"}],
                checklist=[],
                mode="overwrite",
            )
            revs = store.list_revisions()
            self.assertEqual(len(revs), 1)
            self.assertEqual(revs[0]["reason"], "overwrite_backup")
            # Restore brings back all 3 passed tasks
            restored = store.restore_revision(revs[0]["rev"])
            self.assertEqual([t["id"] for t in restored["tasks"]], ["t1", "t2", "t3"])
            self.assertTrue(all(t["status"] == "passed" for t in restored["tasks"]))
            # Pre-restore auto-backup was created too
            self.assertEqual(len(store.list_revisions()), 2)

    def test_edit_creates_diff_resets_only_edited_and_flags_downstream(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = _seed_plan(Path(td))
            plan = store.update_plan_delta(
                operations=[
                    {
                        "op": "edit",
                        "task_id": "t2",
                        "reason": "Add output Pi-filter",
                        "changes": {
                            "instruction": "Build power schematic with Pi-filter",
                            "target_files": ["schematics/Power.kicad_sch", "docs/emi.md"],
                        },
                    }
                ],
                summary="Add Pi-filter to power sheet",
            )
            by_id = {t["id"]: t for t in plan["tasks"]}
            self.assertEqual(by_id["t1"]["status"], "passed")
            self.assertFalse(by_id["t1"].get("needs_review"))
            self.assertEqual(by_id["t2"]["status"], "redo")
            self.assertEqual(by_id["t2"]["change_type"], "edited")
            self.assertTrue(len(by_id["t2"]["change_diff"]) >= 2)
            # Downstream passed task stays passed with soft needs_review flag
            self.assertEqual(by_id["t3"]["status"], "passed")
            self.assertTrue(by_id["t3"]["needs_review"])
            self.assertIn("t2", by_id["t3"]["review_reason"])

    def test_add_discard_replace_split_preserve_lineage_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = _seed_plan(Path(td))
            plan = store.update_plan_delta(
                operations=[
                    {"op": "add", "task": {"id": "t4", "title": "BOM Expand", "phase_id": "p2"}},
                    {"op": "discard", "task_id": "t4", "reason": "Merged into t2"},
                    {
                        "op": "replace",
                        "task_id": "t1",
                        "reason": "Switch IC to LTC3119",
                        "new_tasks": [{"id": "t1_ltc", "title": "LTC3119 Specs", "instruction": "Read LTC3119 PDF"}],
                    },
                    {
                        "op": "split",
                        "task_id": "t2",
                        "reason": "Too dense for 1 worker",
                        "subtasks": [
                            {"id": "t2a", "title": "Input Prot", "instruction": "Fuse + TVS + P-MOS"},
                            {"id": "t2b", "title": "Core Buck-Boost", "instruction": "IC + L1 + caps", "depends_on": ["t2a"]},
                        ],
                    },
                ],
                summary="Comprehensive delta test",
            )
            by_id = {t["id"]: t for t in plan["tasks"]}
            # Discarded kept visible
            self.assertEqual(by_id["t4"]["status"], "discarded")
            self.assertTrue(is_archived_task(by_id["t4"]))
            # Superseded kept visible & downstream rewired to replacement
            self.assertEqual(by_id["t1"]["status"], "superseded")
            self.assertEqual(by_id["t1"]["replaced_by"], ["t1_ltc"])
            self.assertIn("t1_ltc", by_id["t2a"]["depends_on"])
            # Split parent kept visible & subtasks marked smaller children + t3 rewired to leaf t2b
            self.assertEqual(by_id["t2"]["status"], "split")
            self.assertEqual(by_id["t2"]["split_into"], ["t2a", "t2b"])
            self.assertTrue(by_id["t2a"]["is_subtask"])
            self.assertEqual(by_id["t2a"]["parent_task_id"], "t2")
            self.assertIn("t2b", by_id["t3"]["depends_on"])
            self.assertNotIn("t2", by_id["t3"]["depends_on"])

            counts = compute_plan_counts(plan)
            # Active: t1_ltc, t2a, t2b, t3 (=4); Archived: t1, t2, t4 (=3)
            self.assertEqual(counts["active_total"], 4)
            self.assertEqual(counts["archived_count"], 3)
            self.assertEqual(counts["active_passed"], 1)  # only t3

            # Once active tasks pass, phase gates become verified despite archived tasks
            for tid in ("t1_ltc", "t2a", "t2b"):
                store.update_task(tid, status="passed")
            cur = store.load_plan()
            for c in cur["checklist"]:
                if c.get("status") != "archived":
                    store.update_checklist_item(c["id"], "passed", "ok")
            gates = compute_phase_gate_status(store.load_plan())
            self.assertEqual(gates["p1"], "verified")
            self.assertEqual(gates["p2"], "verified")

    def test_merge_mode_preserves_untouched_passed_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = _seed_plan(Path(td))
            plan = store.save_plan(
                title="Merged",
                summary="Add t4, tweak t2, leave t1/t3 untouched",
                tasks=[
                    {"id": "t1", "title": "IC Specs", "instruction": "Read TPS552892 PDF", "phase_id": "p1", "role": "research", "target_files": ["docs/spec.json"], "verify_cmd": "echo ok", "assigned_endpoints": ["nemotron"]},
                    {"id": "t2", "title": "Power Sheet v2", "instruction": "Build power schematic v2", "phase_id": "p2", "role": "pcb", "depends_on": ["t1"], "target_files": ["schematics/Power.kicad_sch"], "verify_cmd": "echo ok", "assigned_endpoints": ["nemotron"]},
                    {"id": "t3", "title": "Assemble Top", "instruction": "Assemble top sheet", "phase_id": "p2", "role": "pcb", "depends_on": ["t2"], "target_files": ["schematics/Top.kicad_sch"], "verify_cmd": "echo ok", "assigned_endpoints": ["nemotron"]},
                    {"id": "t4", "title": "EMI Notes", "instruction": "Document EMI layout", "phase_id": "p2", "role": "research"},
                ],
                checklist=[],
                mode="merge",
            )
            by_id = {t["id"]: t for t in plan["tasks"]}
            self.assertEqual(by_id["t1"]["status"], "passed")
            self.assertEqual(by_id["t2"]["status"], "redo")
            self.assertEqual(by_id["t3"]["status"], "passed")
            self.assertTrue(by_id["t3"]["needs_review"])
            self.assertEqual(by_id["t4"]["status"], "pending")
            self.assertEqual(by_id["t4"]["change_type"], "added")

    def test_replace_task_with_subtasks_preserves_old_card(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = _seed_plan(Path(td))
            plan = store.replace_task_with_subtasks(
                old_task_id="t2",
                new_tasks=[
                    {"id": "t2_part1", "title": "Part 1"},
                    {"id": "t2_part2", "title": "Part 2", "depends_on": ["t2_part1"]},
                ],
                replan_summary="Auto-split after timeout",
                auto_replanned=True,
            )
            by_id = {t["id"]: t for t in plan["tasks"]}
            self.assertEqual(by_id["t2"]["status"], "split")
            self.assertEqual(by_id["t2"]["split_into"], ["t2_part1", "t2_part2"])
            self.assertTrue(by_id["t2_part1"]["is_subtask"])
            self.assertIn("t2_part2", by_id["t3"]["depends_on"])
            self.assertEqual(len(store.list_revisions()), 1)


if __name__ == "__main__":
    unittest.main()
