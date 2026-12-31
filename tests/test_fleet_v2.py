"""Unit & integration tests for OpenCode Fleet v2 (state, node_agent, planner, executor, MCP server)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.state import FleetStateStore
from node.node_agent import NodeController
from mcp_server.planner import PlanStore
from mcp_server.executor import (
    FleetExecutor,
    MAX_TOTAL_CONTEXT_CHARS,
    _build_context_blobs,
    extract_files,
)
from mcp_server.server import TOOLS, handle_tool_call


class FleetV2Tests(unittest.TestCase):
    def test_state_store_master_mode_and_node_toggles(self):
        with tempfile.TemporaryDirectory() as td:
            st = FleetStateStore(state_path=Path(td) / "fleet_state.json")
            st.set_master("nemotron")
            st.set_mode("execute")
            st.set_node_enabled("lenovo-i9", False)
            st.set_node_model("lenovo-i7", "qwen2.5-coder:14b")
            data = st.read()
            self.assertEqual(data["active_master"], "nemotron")
            self.assertEqual(data["active_mode"], "execute")
            self.assertFalse(data["enabled_nodes"]["lenovo-i9"])
            self.assertEqual(data["selected_models"]["lenovo-i7"], "qwen2.5-coder:14b")
            with self.assertRaises(ValueError):
                st.set_master("invalid-master")

    def test_node_controller_lock_and_claim(self):
        with tempfile.TemporaryDirectory() as td:
            ctrl = NodeController("lenovo-i9", "Lenovo_P14-i9", state_dir=Path(td), dry_run_systemctl=True)
            self.assertTrue(ctrl.orchestrator_control_enabled)
            ok = ctrl.claim("asus-orchestrator", "task-1")
            self.assertTrue(ok["ok"])
            self.assertEqual(ctrl.active_claim["user"], "asus-orchestrator")

            ctrl.set_orchestrator_control(False)
            self.assertFalse(ctrl.orchestrator_control_enabled)
            self.assertIsNone(ctrl.active_claim)
            blocked = ctrl.claim("asus-orchestrator", "task-2")
            self.assertFalse(blocked["ok"])

    def test_plan_store_lifecycle(self):
        with tempfile.TemporaryDirectory() as ws:
            ps = PlanStore(ws)
            plan = ps.save_plan(
                title="Add calculator",
                summary="Implement add()",
                tasks=[{"id": "t1", "instruction": "Write calc.py", "target_files": ["calc.py"]}],
                checklist=[{"id": "c1", "description": "add works", "verify_cmd": "python3 -c 'import calc; assert calc.add(2,3)==5'"}],
                master="deepseek",
            )
            self.assertEqual(plan["status"], "planned")
            ps.update_task("t1", status="passed", last_worker="lenovo-i7:qwen2.5-coder:14b")
            self.assertEqual(ps.load_plan()["status"], "executed")
            ps.update_checklist_item("c1", "passed", "ok")
            self.assertEqual(ps.load_plan()["status"], "verified")

    def test_executor_retry_model_switch_and_master_escalation(self):
        with tempfile.TemporaryDirectory() as ws:
            fake_nodes = [
                {
                    "id": "lenovo-i7",
                    "name": "Lenovo_P14-i7",
                    "online": True,
                    "agent_online": True,
                    "enabled_by_user": True,
                    "orchestrator_control_enabled": True,
                    "ollama_status": "active",
                    "ollama_url": "http://10.206.180.162:11434",
                    "installed_models": ["qwen2.5-coder:14b", "gpt-oss:20b"],
                    "loaded_models": ["qwen2.5-coder:14b"],
                },
                {
                    "id": "lenovo-i9",
                    "name": "Lenovo_P14-i9",
                    "online": True,
                    "agent_online": True,
                    "enabled_by_user": False,  # Excluded!
                    "orchestrator_control_enabled": True,
                    "ollama_status": "active",
                    "ollama_url": "http://10.206.180.49:11434",
                    "installed_models": ["qwen2.5-coder:14b"],
                    "loaded_models": ["qwen2.5-coder:14b"],
                },
            ]

            class FakeClient:
                def __init__(self):
                    self.actions = []
                def get_all_nodes(self):
                    return fake_nodes
                def node_action(self, nid, action, **kw):
                    self.actions.append((nid, action))
                    return {"ok": True}

            used_models = []
            def fake_chat(node, model, messages, timeout):
                used_models.append((node["id"], model))
                if len(used_models) == 1:
                    code = "def add(a, b): return a - b\n"
                else:
                    self.assertIn("AssertionError", messages[-1]["content"])
                    code = "def add(a, b): return a + b\n"
                return f"===FILE: calc.py===\n{code}===END_FILE===\n"

            fc = FakeClient()
            ex = FleetExecutor(fc, chat_fn=fake_chat)
            res = ex.execute_task(
                instruction="Implement add(a, b)",
                workspace_dir=ws,
                target_files=["calc.py"],
                verify_cmd="python3 -c 'import calc; assert calc.add(2, 3) == 5'",
                max_retries=2,
            )
            self.assertEqual(res["status"], "passed")
            self.assertEqual(used_models[0], ("lenovo-i7", "qwen2.5-coder:14b"))
            self.assertEqual(used_models[1], ("lenovo-i7", "gpt-oss:20b"))
            self.assertTrue((Path(ws) / "calc.py").is_file())
            self.assertNotIn(("lenovo-i9", "claim"), fc.actions)

            # Path outside workspace rejected
            bad = ex.execute_task("x", ws, ["/etc/passwd"])
            self.assertEqual(bad["status"], "error")

            # Always-failing verification escalates to Master
            ex_fail = FleetExecutor(fc, chat_fn=lambda n, m, msgs, t: "===FILE: bad.py===\nX=0\n===END_FILE===\n")
            esc = ex_fail.execute_task("x", ws, ["bad.py"], verify_cmd="python3 -c 'import bad; assert bad.X==1'", max_retries=1)
            self.assertEqual(esc["status"], "escalate_to_master")

    def test_node_controller_fallback_ollama_url_discovers_models(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        class FakeOllama(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                if self.path == "/api/tags":
                    body = json.dumps({"models": [{"name": "qwen2.5-coder:14b"}, {"name": "gpt-oss:20b"}]}).encode()
                elif self.path == "/api/ps":
                    body = json.dumps({"models": [{"name": "qwen2.5-coder:14b"}]}).encode()
                else:
                    body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(("127.0.0.1", 0), FakeOllama)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                # Primary URL is dead port 1; fallback hits our FakeOllama
                ctrl = NodeController(
                    "lenovo-i9",
                    "Lenovo_P14-i9",
                    ollama_url="http://127.0.0.1:1",
                    fallback_ollama_urls=[f"http://127.0.0.1:{port}"],
                    state_dir=Path(td),
                    dry_run_systemctl=True,
                )
                installed, loaded = ctrl.ollama_models()
                self.assertEqual(installed, ["qwen2.5-coder:14b", "gpt-oss:20b"])
                self.assertEqual(loaded, ["qwen2.5-coder:14b"])
                self.assertEqual(ctrl.ollama_url, f"http://127.0.0.1:{port}")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_stdio_handshake(self):
        server = ROOT / "mcp_server" / "server.py"
        proc = subprocess.Popen(
            [sys.executable, str(server)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            for m in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            ):
                proc.stdin.write(json.dumps(m) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            lines = [json.loads(l) for l in proc.stdout.read().splitlines() if l.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "fleet-v2")
            self.assertEqual(len(lines[1]["result"]["tools"]), len(TOOLS))
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=5)

    def test_extract_files_hardening_and_normalization(self):
        # Unclosed final ===FILE:=== block and ./ prefix normalization
        raw = "===FILE: ./src/a.js===\nexport const a = 1;\n===END_FILE===\n===FILE: tests/a.test.js===\nconsole.log(1);"
        out = extract_files(raw, ["src/a.js", "tests/a.test.js"])
        self.assertIn("src/a.js", out)
        self.assertIn("tests/a.test.js", out)
        self.assertIn("export const a = 1;", out["src/a.js"])

        # Markdown heading + fenced code block fallback for multi-file output
        raw_md = "## File: src/x.js\n```js\nexport const x = 2;\n```\n\n**tests/x.test.js**\n```js\nconsole.log(2);\n```"
        out_md = extract_files(raw_md, ["src/x.js", "tests/x.test.js"])
        self.assertEqual(set(out_md.keys()), {"src/x.js", "tests/x.test.js"})

    def test_context_budget_truncates_large_files(self):
        with tempfile.TemporaryDirectory() as ws:
            big = Path(ws) / "big.json"
            big.write_text("x" * 66500, encoding="utf-8")
            blobs = _build_context_blobs(Path(ws), [], ["big.json"])
            self.assertEqual(len(blobs), 1)
            self.assertLessEqual(len(blobs[0]), MAX_TOTAL_CONTEXT_CHARS + 100)
            self.assertIn("TRUNCATED", blobs[0])

    def test_strict_node_non_coding_filter_and_escalation_model(self):
        with tempfile.TemporaryDirectory() as ws:
            fake_nodes = [
                {
                    "id": "lenovo-i9",
                    "name": "Lenovo_P14-i9",
                    "online": True,
                    "agent_online": True,
                    "enabled_by_user": True,
                    "orchestrator_control_enabled": True,
                    "ollama_status": "active",
                    "ollama_url": "http://10.206.180.49:11434",
                    "installed_models": ["qwen2.5-coder:7b", "hf.co/mradermacher/BlenderLLM-GGUF:Q5_K_M"],
                    "loaded_models": ["qwen2.5-coder:7b"],
                },
                {
                    "id": "asus-tuf",
                    "name": "ASUS-TUF",
                    "online": True,
                    "agent_online": True,
                    "enabled_by_user": True,
                    "orchestrator_control_enabled": True,
                    "ollama_status": "active",
                    "ollama_url": "http://127.0.0.1:11434",
                    "installed_models": ["devstral-small-2:24b"],
                    "loaded_models": ["devstral-small-2:24b"],
                },
            ]

            class FakeClient:
                def get_all_nodes(self):
                    return fake_nodes
                def node_action(self, nid, action, **kw):
                    return {"ok": True}

            called = []
            def fake_chat(node, model, messages, timeout):
                called.append((node["id"], model))
                return "no delimiters at all"

            ex = FleetExecutor(FakeClient(), chat_fn=fake_chat)
            res = ex.execute_task(
                instruction="Write a.py",
                workspace_dir=ws,
                target_files=["a.py"],
                preferred_node="lenovo-i9",
                max_retries=2,
                strict_node=True,
                task_id="test-strict",
            )
            self.assertEqual(res["status"], "escalate_to_master")
            # Stayed strictly on lenovo-i9 and never picked BlenderLLM
            self.assertEqual(called, [("lenovo-i9", "qwen2.5-coder:7b")])
            # Preserves node & model on escalation
            self.assertEqual(res["node"], "lenovo-i9")
            self.assertEqual(res["model"], "qwen2.5-coder:7b")

    def test_plan_store_accepts_escalate_to_master(self):
        with tempfile.TemporaryDirectory() as ws:
            ps = PlanStore(ws)
            ps.save_plan(
                title="Escalation status test",
                summary="Verify plan status transitions",
                tasks=[{"id": "t1", "instruction": "Write x.py", "target_files": ["x.py"]}],
                checklist=[],
            )
            ps.update_task("t1", status="escalate_to_master", last_worker="lenovo-i9:qwen2.5-coder:7b")
            self.assertEqual(ps.load_plan()["status"], "executed")

    def test_smoke_test_tool(self):
        fake_nodes = [
            {
                "id": "lenovo-i9",
                "name": "Lenovo_P14-i9",
                "online": True,
                "agent_online": True,
                "enabled_by_user": True,
                "orchestrator_control_enabled": True,
                "ollama_status": "active",
                "ollama_url": "http://10.206.180.49:11434",
                "installed_models": ["qwen2.5-coder:7b"],
                "loaded_models": ["qwen2.5-coder:7b"],
            }
        ]

        class FakeClient:
            def get_all_nodes(self):
                return fake_nodes
            def node_action(self, nid, action, **kw):
                return {"ok": True}

        ex = FleetExecutor(
            FakeClient(),
            chat_fn=lambda n, m, msgs, t: "===FILE: hello.txt===\nSMOKE_OK\n===END_FILE===\n",
        )
        out = handle_tool_call("fleet_smoke_test", {}, FakeClient(), ex)
        self.assertTrue(out["ok"])
        self.assertEqual(out["passed"], 1)
        self.assertEqual(out["results"][0]["model"], "qwen2.5-coder:7b")

    def test_next_mode_hint_and_sync_agent_to_opencode(self):
        from orchestrator.fleet_client import sync_agent_to_opencode

        with tempfile.TemporaryDirectory() as td:
            st = FleetStateStore(state_path=Path(td) / "fleet_state.json")
            st.update(next_mode_hint="fix-execute")
            self.assertEqual(st.read()["next_mode_hint"], "fix-execute")

            oc = Path(td) / "opencode.json"
            oc.write_text(json.dumps({"default_agent": "fleet-execute"}), encoding="utf-8")
            ok, msg = sync_agent_to_opencode("fleet-plan", oc_path=oc)
            self.assertTrue(ok, msg)
            self.assertEqual(json.loads(oc.read_text(encoding="utf-8"))["default_agent"], "fleet-plan")
            ok_bad, _ = sync_agent_to_opencode("fleet-fast", oc_path=oc)
            self.assertFalse(ok_bad)

    def test_antigravity_bridge_status_and_escalation(self):
        from mcp_server.antigravity_bridge import (
            AntigravityBridge,
            _looks_like_quota_error,
            _remaining_cooldown,
            _reset_cooldown,
            _trip_cooldown,
            sdk_status,
        )

        _reset_cooldown()
        st = sdk_status()
        self.assertIn("available", st)
        self.assertIn("backend", st)
        self.assertIn("agy_installed", st)
        self.assertIn("sdk_installed", st)
        self.assertIn("api_key_set", st)
        self.assertTrue(_looks_like_quota_error("HTTP 429 quota exceeded"))
        _trip_cooldown(30.0)
        self.assertGreater(_remaining_cooldown(), 0.0)
        _reset_cooldown()

        with tempfile.TemporaryDirectory() as ws:
            ps = PlanStore(ws)
            ps.save_plan(
                title="AGY escalation test",
                summary="Test bridge updates plan",
                tasks=[{"id": "t1", "instruction": "Write mul.py", "target_files": ["mul.py"]}],
                checklist=[],
            )
            bridge = AntigravityBridge(
                runner_fn=lambda p, s, t: "===FILE: mul.py===\ndef mul(a, b): return a * b\n===END_FILE===\n"
            )
            res = handle_tool_call(
                "fleet_escalate_antigravity",
                {
                    "task_id": "t1",
                    "instruction": "Implement mul(a, b)",
                    "workspace_dir": ws,
                    "target_files": ["mul.py"],
                    "verify_cmd": "python3 -c 'import mul; assert mul.mul(3, 4) == 12'",
                },
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                bridge=bridge,
            )
            self.assertEqual(res["status"], "passed")
            self.assertEqual(res["provider"], "agy-cli")
            self.assertTrue((Path(ws) / "mul.py").is_file())
            self.assertEqual(ps.load_plan()["tasks"][0]["last_worker"], "agy-cli")
            self.assertEqual(ps.load_plan()["status"], "executed")

            # Path outside workspace rejected
            bad = bridge.escalate_task("x", ws, ["/etc/passwd"])
            self.assertEqual(bad["status"], "error")

    def test_plan_roles_assignments_and_partial_batch(self):
        with tempfile.TemporaryDirectory() as ws:
            ps = PlanStore(ws)
            plan = ps.save_plan(
                title="Multi-role plan",
                summary="Test roles, empty default endpoints, and subset selection",
                tasks=[
                    {"id": "t1", "title": "Build API", "role": "coding", "skills_needed": ["python", "tests"], "target_files": ["api.py"]},
                    {"id": "t2", "title": "3D Scene", "role": "graphics", "skills_needed": ["bpy"], "target_files": ["scene.py"]},
                    {"id": "t3", "title": "Verify All", "role": "analyzer", "skills_needed": ["qa"], "target_files": ["qa.py"]},
                ],
                checklist=[],
            )
            self.assertEqual(plan["tasks"][0]["role"], "coding")
            self.assertEqual(plan["tasks"][0]["skills_needed"], ["python", "tests"])
            self.assertEqual(plan["tasks"][0]["assigned_endpoints"], [])
            self.assertEqual(plan["tasks"][1]["role"], "graphics")
            self.assertEqual(plan["tasks"][2]["role"], "analyzer")
            self.assertEqual(len(ps.pending_tasks()), 3)

            # User assigns 2 of 3 tasks and selects only those 2 for batch 1
            ps.save_assignments(
                {"t1": ["lenovo-i9"], "t2": ["agy-cli", "deepseek"], "t3": []},
                selected_task_ids=["t1", "t2"],
            )
            saved = ps.load_plan()
            self.assertEqual(saved["selected_task_ids"], ["t1", "t2"])
            self.assertEqual(saved["tasks"][0]["assigned_endpoints"], ["lenovo-i9"])
            # Strictly 1 endpoint per task (extra endpoints trimmed)
            self.assertEqual(saved["tasks"][1]["assigned_endpoints"], ["agy-cli"])
            self.assertEqual(saved["tasks"][2]["assigned_endpoints"], [])

    def test_checklist_assignments_and_task_redo(self):
        with tempfile.TemporaryDirectory() as ws:
            ps = PlanStore(ws)
            plan = ps.save_plan(
                title="Analyze assignment test",
                summary="Test check endpoint assignment and task redo",
                tasks=[{"id": "t1", "title": "API", "role": "coding", "target_files": ["api.py"]}],
                checklist=[
                    {"id": "c1", "description": "Unit tests pass", "verify_cmd": "true", "task_id": "t1"},
                    {"id": "c2", "description": "Lint passes", "verify_cmd": "false", "task_id": "t1"},
                ],
            )
            self.assertEqual(plan["checklist"][0]["assigned_endpoints"], [])
            ps.save_checklist_assignments(
                {"c1": ["lenovo-i9"], "c2": ["agy-cli"]},
                selected_check_ids=["c2"],
                recovery_actions={"c2": "redo"},
            )
            saved = ps.load_plan()
            self.assertEqual(saved["selected_check_ids"], ["c2"])
            self.assertEqual(saved["checklist"][1]["assigned_endpoints"], ["agy-cli"])
            self.assertEqual(saved["checklist"][1]["recovery_action"], "redo")

            ps.update_task("t1", status="passed")
            ps.reset_task_for_redo("t1", new_endpoints=["nemotron"])
            redo_plan = ps.load_plan()
            self.assertEqual(redo_plan["tasks"][0]["status"], "pending")
            self.assertEqual(redo_plan["tasks"][0]["assigned_endpoints"], ["nemotron"])
            self.assertIn("t1", redo_plan["selected_task_ids"])

    def test_history_log_metrics_and_recommendations(self):
        from mcp_server.history_log import get_history_summary, recommend_endpoints, record_outcome

        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "task_history.jsonl"
            sp = Path(td) / "task_history_summary.json"
            record_outcome(phase="execute", task_id="t1", role="coding", endpoint="lenovo-i9", model="qwen2.5-coder:7b", status="passed", elapsed_s=12.0, attempts=1, history_path=hp, summary_path=sp)
            record_outcome(phase="execute", task_id="t2", role="coding", endpoint="lenovo-i9", model="qwen2.5-coder:7b", status="failed", elapsed_s=48.0, attempts=2, history_path=hp, summary_path=sp)
            record_outcome(phase="execute", task_id="t3", role="coding", endpoint="agy-cli", model="agy-cli", status="passed", elapsed_s=8.0, attempts=1, history_path=hp, summary_path=sp)

            coding = get_history_summary("coding", summary_path=sp)["entries"]
            self.assertEqual(len(coding), 2)
            # agy-cli (100% @ 8s) ranks ahead of lenovo-i9 (50% @ 30s)
            self.assertEqual(coding[0]["endpoint"], "agy-cli")
            self.assertEqual(coding[0]["success_rate"], 100.0)
            self.assertEqual(coding[1]["endpoint"], "lenovo-i9")
            self.assertEqual(coding[1]["failure_rate"], 50.0)
            self.assertEqual(coding[1]["avg_elapsed_s"], 30.0)

            recs = recommend_endpoints("coding", available_endpoint_ids=["lenovo-i9"], top_k=1, summary_path=sp)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["endpoint"], "lenovo-i9")
            self.assertEqual(len(hp.read_text(encoding="utf-8").splitlines()), 3)

    def test_live_status_report_tags_and_autoupdate(self):
        with tempfile.TemporaryDirectory() as ws:
            ps = PlanStore(ws)
            ps.save_plan(
                title="Status Report Test",
                summary="Verify all required tags",
                tasks=[
                    {"id": "t1", "title": "Build core", "role": "coding", "target_files": ["core.py"]},
                    {"id": "t2", "title": "Build UI", "role": "graphics", "target_files": ["ui.py"]},
                    {"id": "t3", "title": "Fix bug", "role": "coding", "target_files": ["fix.py"]},
                ],
                checklist=[
                    {"id": "c1", "description": "Core passes", "verify_cmd": "true", "task_id": "t1"},
                    {"id": "c2", "description": "UI passes", "verify_cmd": "false", "task_id": "t2"},
                ],
            )
            ps.update_task("t1", status="running", attempts=1)
            md = ps.status_path.read_text(encoding="utf-8")
            self.assertIn("ONGOING", md)

            ps.update_task("t1", status="passed", attempts=2, last_worker="lenovo-i9:qwen2.5-coder:7b")
            ps.update_task("t2", status="verify_failed", attempts=2, last_error="AssertionError")
            ps.reset_task_for_redo("t3", new_endpoints=["agy-cli"])
            ps.update_checklist_item("c1", "passed", "ok")
            ps.update_checklist_item("c2", "failed", "exit 1")

            md2 = ps.status_path.read_text(encoding="utf-8")
            self.assertIn("CORRECTLY COMPLETED", md2)
            self.assertIn("RETRY (try #2)", md2)
            self.assertIn("PARTIALLY COMPLETED (HAS BUGS)", md2)
            self.assertIn("BUG FIX (try #1)", md2)
            self.assertIn("VERIFIED", md2)
            self.assertIn("VALIDATION FAILED", md2)

    def test_fleet_assign_chooser_tool(self):
        with tempfile.TemporaryDirectory() as ws:
            st = FleetStateStore(state_path=Path(ws) / "state.json")

            class FakeClient:
                def __init__(self):
                    self.store = st

            fc = FakeClient()
            missing = handle_tool_call("fleet_open_assign_chooser", {"workspace_dir": ws}, fc, None)  # type: ignore[arg-type]
            self.assertFalse(missing["ok"])

            ps = PlanStore(ws)
            ps.save_plan(
                title="Iterative batch",
                summary="Test chooser",
                tasks=[{"id": "t1", "title": "T1"}, {"id": "t2", "title": "T2"}],
                checklist=[{"id": "c1", "description": "C1", "task_id": "t1"}],
            )
            ok = handle_tool_call("fleet_open_assign_chooser", {"workspace_dir": ws}, fc, None)  # type: ignore[arg-type]
            self.assertTrue(ok["ok"])
            self.assertEqual(ok["pending_tasks"], 2)
            self.assertEqual(ok["open_checks"], 1)
            self.assertEqual(st.read()["active_mode"], "assign")
            self.assertEqual(st.read()["next_mode_hint"], "assign-chooser")

    def test_agy_review_check_verdict_parsing(self):
        from mcp_server.antigravity_bridge import AntigravityBridge

        b_pass = AntigravityBridge(runner_fn=lambda p, s, t: "PASSED\nAll exports verified.")
        self.assertEqual(b_pass.review_check("check exports", "/tmp")["status"], "passed")

        b_fail = AntigravityBridge(runner_fn=lambda p, s, t: "FAILED\nMissing handle_error().")
        r_fail = b_fail.review_check("check error handling", "/tmp")
        self.assertEqual(r_fail["status"], "failed")
        self.assertIn("Missing handle_error", r_fail["evidence"])

        b_amb = AntigravityBridge(runner_fn=lambda p, s, t: "Looks mostly okay maybe.")
        self.assertEqual(b_amb.review_check("check style", "/tmp")["status"], "manual_review")

    def test_execute_batch_blocks_unmet_depends_on(self):
        with tempfile.TemporaryDirectory() as ws:
            st = FleetStateStore(state_path=Path(ws) / "state.json")

            class FakeClient:
                def __init__(self):
                    self.store = st
                def get_all_nodes(self):
                    return []

            ps = PlanStore(ws)
            ps.save_plan(
                title="Deps test",
                summary="Verify backend depends_on guard",
                tasks=[
                    {"id": "t1", "title": "Base", "target_files": ["base.py"]},
                    {"id": "t2", "title": "Child", "depends_on": ["t1"], "target_files": ["child.py"]},
                ],
                checklist=[],
            )
            res = handle_tool_call("fleet_execute_batch", {"workspace_dir": ws, "task_ids": ["t2"]}, FakeClient(), FleetExecutor(FakeClient()))  # type: ignore[arg-type]
            self.assertEqual(res["total"], 1)
            self.assertEqual(res["results"][0]["task_id"], "t2")
            self.assertEqual(res["results"][0]["status"], "blocked_by_dependency")

    def test_fleet_client_discovered_node_lookup_and_persistence(self):
        from orchestrator.fleet_client import FleetClient
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "fleet.json"
            cfg_path.write_text(json.dumps({"zerotier_subnet": "10.206.180.0/24", "nodes": []}), encoding="utf-8")
            st = FleetStateStore(state_path=Path(td) / "state.json", fleet_config_path=cfg_path)
            client = FleetClient(fleet_config_path=cfg_path, state_store=st, token="")
            client._discovered_path = Path(td) / "discovered_nodes.json"
            client._discovered_nodes = {
                "10.206.180.77": {
                    "id": "srv-gpu1",
                    "name": "GPU-Server-1",
                    "ip": "10.206.180.77",
                    "agent_port": 9100,
                    "ollama_port": 11434,
                    "is_local": False,
                    "role": "worker",
                    "enabled": False,
                    "auto_discovered": True,
                }
            }
            client._save_discovered_nodes()
            reloaded = client._load_discovered_nodes()
            self.assertIn("10.206.180.77", reloaded)
            self.assertIsNotNone(client.find_node("srv-gpu1"))
            self.assertEqual(client.find_node("GPU-Server-1")["ip"], "10.206.180.77")

    def test_fleet_node_cli_against_local_agent(self):
        from http.server import ThreadingHTTPServer
        import threading
        from node.node_agent import make_handler
        from node import fleet_node_cli

        with tempfile.TemporaryDirectory() as td:
            ctrl = NodeController(
                node_id="srv-test",
                node_name="Headless-Test",
                state_dir=Path(td),
                dry_run_systemctl=True,
            )
            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(ctrl))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                self.assertEqual(fleet_node_cli.main(["--agent-url", base, "probe"]), 0)
                self.assertEqual(fleet_node_cli.main(["--agent-url", base, "disable"]), 0)
                self.assertFalse(ctrl.orchestrator_control_enabled)
                self.assertEqual(fleet_node_cli.main(["--agent-url", base, "enable"]), 0)
                self.assertTrue(ctrl.orchestrator_control_enabled)
                self.assertEqual(fleet_node_cli.main(["--agent-url", base, "status", "--json"]), 0)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_compute_task_waves_diamond_dag_and_cycles(self):
        from mcp_server.planner import compute_task_waves

        tasks = [
            {"id": "t1", "depends_on": []},
            {"id": "t2", "depends_on": ["t1"]},
            {"id": "t3", "depends_on": ["t1"]},
            {"id": "t4", "depends_on": ["t2", "t3"]},
        ]
        info = compute_task_waves(tasks)
        self.assertEqual(info["waves"], {"t1": 1, "t2": 2, "t3": 2, "t4": 3})
        self.assertEqual(info["unlocks"]["t1"], ["t2", "t3"])
        self.assertEqual(info["unlocks"]["t2"], ["t4"])
        self.assertEqual(info["max_wave"], 3)
        self.assertEqual(info["cycles"], [])

        cyc = compute_task_waves([
            {"id": "a", "depends_on": ["b"]},
            {"id": "b", "depends_on": ["a"]},
        ])
        self.assertEqual(sorted(cyc["cycles"]), ["a", "b"])

    def test_score_complexity_tiers_and_auto_phases(self):
        from mcp_server.planner import compute_phase_gate_status, score_complexity

        simple = score_complexity(
            [{"id": "t1", "title": "Add helper", "role": "coding", "target_files": ["a.py"], "depends_on": []}],
            [{"id": "c1", "task_id": "t1"}],
        )
        self.assertEqual(simple["tier"], "simple")
        self.assertEqual(simple["recommended_phases"], 1)

        moderate = score_complexity(
            [
                {"id": "t1", "title": "Schema", "role": "coding", "target_files": ["schema.py"], "depends_on": []},
                {"id": "t2", "title": "Calc", "role": "math", "target_files": ["calc.py"], "depends_on": ["t1"]},
                {"id": "t3", "title": "IO", "role": "coding", "target_files": ["io_mod.py"], "depends_on": ["t1"]},
            ],
            [{"id": "c1", "task_id": "t1"}, {"id": "c2", "task_id": "t2"}, {"id": "c3", "task_id": "t3"}],
        )
        self.assertEqual(moderate["tier"], "moderate")
        self.assertEqual(moderate["recommended_phases"], 2)

        complex_cx = score_complexity(
            [
                {"id": "t1", "title": "Auth schema", "role": "coding", "target_files": ["a.py", "b.py"], "depends_on": []},
                {"id": "t2", "title": "Math", "role": "math", "target_files": ["c.py"], "depends_on": ["t1"]},
                {"id": "t3", "title": "Blender scene", "role": "graphics", "target_files": ["d.py", "e.py"], "depends_on": ["t1"]},
                {"id": "t4", "title": "Verify", "role": "analyzer", "target_files": ["f.py"], "depends_on": ["t2", "t3"]},
            ],
            [{"id": f"c{i}", "task_id": "t1"} for i in range(1, 7)],
        )
        self.assertEqual(complex_cx["tier"], "complex")
        self.assertGreaterEqual(complex_cx["recommended_phases"], 3)

        # Auto-derive phases when omitted
        with tempfile.TemporaryDirectory() as ws:
            ps = PlanStore(ws)
            plan = ps.save_plan(
                title="Auto-phase test",
                summary="No explicit phases passed",
                tasks=[
                    {"id": "t1", "target_files": ["base.py"], "depends_on": []},
                    {"id": "t2", "target_files": ["mid.py"], "depends_on": ["t1"]},
                    {"id": "t3", "target_files": ["top.py"], "depends_on": ["t2"]},
                ],
                checklist=[
                    {"id": "c1", "task_id": "t1", "description": "check base"},
                    {"id": "c2", "task_id": "t2", "description": "check mid"},
                    {"id": "c3", "task_id": "t3", "description": "check top"},
                ],
            )
            self.assertEqual(len(plan["phases"]), 3)
            self.assertEqual(plan["phases"][0]["unlocks_phase"], "p2")
            gates0 = compute_phase_gate_status(plan)
            self.assertEqual(gates0["p1"], "pending")
            ps.update_checklist_item("c1", "passed", "ok")
            gates1 = compute_phase_gate_status(ps.load_plan())
            self.assertEqual(gates1["p1"], "verified")
            self.assertEqual(gates1["p2"], "pending")
            ps.update_checklist_item("c2", "failed", "boom")
            gates2 = compute_phase_gate_status(ps.load_plan())
            self.assertEqual(gates2["p2"], "failed")
            md = ps.status_path.read_text(encoding="utf-8")
            self.assertIn("## Phase Gates", md)


if __name__ == "__main__":
    unittest.main()
