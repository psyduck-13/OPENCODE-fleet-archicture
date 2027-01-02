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
            # Stayed strictly on lenovo-i9, never picked BlenderLLM, and performed 1 fast format retry
            self.assertEqual(called, [("lenovo-i9", "qwen2.5-coder:7b"), ("lenovo-i9", "qwen2.5-coder:7b")])
            self.assertTrue(res["attempts"][0].get("format_retried"))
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

    def test_verify_report_retry_budgets_and_stagnation(self):
        from mcp_server.verify_report import (
            default_retry_budget,
            format_bugs_for_prompt,
            load_verify_report,
            parse_verification_bugs,
            should_trigger_redo,
            write_verify_report,
        )

        self.assertEqual(default_retry_budget("low"), 5)
        self.assertEqual(default_retry_budget("simple"), 5)
        self.assertEqual(default_retry_budget("medium"), 10)
        self.assertEqual(default_retry_budget("moderate"), 10)
        self.assertEqual(default_retry_budget("high"), 20)
        self.assertEqual(default_retry_budget("complex"), 20)

        self.assertFalse(should_trigger_redo([4, 3, 2]))
        self.assertTrue(should_trigger_redo([4, 4, 5]))
        self.assertTrue(should_trigger_redo([3, 3, 3]))

        raw = (
            'File "interface.py", line 14, in check\n'
            "AssertionError: expected JST-GH-6P pinout\n"
            "FileNotFoundError: No such file or directory: 'APPROVED_interface.md'\n"
        )
        rep = parse_verification_bugs(raw, task_id="t4", passed=False, previous_bug_count=3, bug_history=[3])
        self.assertEqual(rep["bug_count"], 2)
        self.assertEqual(rep["delta"], -1)
        self.assertEqual(rep["recommended_action"], "fix")
        self.assertIn("FIX:", format_bugs_for_prompt(rep))

        with tempfile.TemporaryDirectory() as ws:
            write_verify_report(ws, "t4", rep)
            loaded = load_verify_report(ws, "t4")
            self.assertEqual(loaded["bug_count"], 2)

            ps = PlanStore(ws)
            plan = ps.save_plan(
                title="Retry test",
                summary="",
                tasks=[
                    {"id": "t1", "complexity": "low", "target_files": ["a.py"]},
                    {"id": "t2", "complexity": "medium", "target_files": ["b.py"]},
                    {"id": "t3", "complexity": "high", "target_files": ["c.py"]},
                ],
                checklist=[],
            )
            budgets = {t["id"]: t["retry_budget"] for t in plan["tasks"]}
            self.assertEqual(budgets, {"t1": 5, "t2": 10, "t3": 20})

            ps.update_task("t2", status="failed", paused_branch=True, stagnated=True)
            updated = ps.set_task_assignment("t2", "agy-cli", retry_budget=15)
            t2 = next(t for t in updated["tasks"] if t["id"] == "t2")
            self.assertEqual(t2["assigned_endpoints"], ["agy-cli"])
            self.assertEqual(t2["retry_budget"], 15)
            self.assertFalse(t2["paused_branch"])
            self.assertEqual(t2["status"], "pending")

    def test_detect_required_mcps(self):
        from mcp_server.planner import detect_required_mcps

        self.assertEqual(detect_required_mcps({"role": "pcb", "target_files": ["FC.kicad_sch"]}), ["kicad"])
        self.assertEqual(detect_required_mcps({"role": "cad", "target_files": ["case.step"]}), ["freecad"])
        self.assertEqual(detect_required_mcps({"role": "graphics", "skills_needed": ["blender", "bpy"]}), ["blender"])
        self.assertEqual(detect_required_mcps({"role": "coding", "target_files": ["utils.py"]}), [])
        self.assertEqual(detect_required_mcps({"required_mcps": ["kicad", "freecad"]}), ["kicad", "freecad"])

    def test_graph_active_tasks_all_endpoints_and_refcount(self):
        from mcp_server.pipeline_runner import PipelineRunner, _canonical_ep_key
        from orchestrator.fleet_client import FleetClient

        self.assertEqual(_canonical_ep_key("agy-cli"), "antigravity")
        self.assertEqual(_canonical_ep_key("nvidia"), "nemotron")
        self.assertEqual(_canonical_ep_key("openai:gpt-6.3-astra"), "openai")
        self.assertEqual(_canonical_ep_key("deepseek-dgx"), "deepseek")
        self.assertEqual(_canonical_ep_key("3:gpt-oss:20b"), "3")
        self.assertEqual(_canonical_ep_key("asus-tuf"), "asus-tuf")

        with tempfile.TemporaryDirectory() as td:
            st_store = FleetStateStore(state_path=Path(td) / "state.json")
            client = FleetClient(state_store=st_store)
            runner = PipelineRunner(td, client=client)

            # Concurrent tasks on same endpoint must keep animation active until all finish
            runner._mark_ep_active("openai", "t5")
            runner._mark_ep_active("openai", "t9")
            runner._mark_ep_active("3", "t6")
            runner._mark_ep_active("deepseek", "t10")
            runner._mark_ep_active("antigravity", "t11")
            runner._mark_ep_active("nemotron", "t12")
            runner._mark_ep_active("asus-tuf", "t13")

            at = st_store.read()["active_tasks"]
            self.assertEqual(at["openai"], "t5,t9")
            self.assertEqual(at["3"], "t6")
            self.assertEqual(at["deepseek"], "t10")
            self.assertEqual(at["antigravity"], "t11")
            self.assertEqual(at["nemotron"], "t12")
            self.assertEqual(at["asus-tuf"], "t13")

            runner._unmark_ep_active("openai", "t5")
            self.assertEqual(st_store.read()["active_tasks"]["openai"], "t9")
            runner._unmark_ep_active("openai", "t9")
            self.assertNotIn("openai", st_store.read()["active_tasks"])

    def test_max_retried_failed_scrap_memory_and_redo_injection(self):
        from mcp_server.verify_report import (
            format_scrap_memory_for_prompt,
            lessons_learned_path,
            load_scrap_report,
            load_workspace_lessons,
            parse_verification_bugs,
            scrap_report_md_path,
            scrap_report_path,
            write_scrap_report,
        )

        with tempfile.TemporaryDirectory() as td:
            rep1 = parse_verification_bugs(
                'File "fc.py", line 12\nImportError: cannot import name "PinMap"',
                task_id="t7",
                passed=False,
            )
            rep2 = parse_verification_bugs(
                'File "fc.py", line 12\nImportError: cannot import name "PinMap"\nAssertionError: dshot pin mismatch',
                task_id="t7",
                passed=False,
            )
            s1 = write_scrap_report(
                td,
                "t7",
                reason="Stagnated ([1, 2, 2])",
                endpoint="3",
                model="gpt-oss:20b",
                attempts=3,
                retry_budget=5,
                bug_history=[1, 2, 2],
                attempt_reports=[rep1, rep2],
                task_title="FC power and boot",
            )
            self.assertTrue(scrap_report_path(td, "t7").is_file())
            self.assertTrue(scrap_report_md_path(td, "t7").is_file())
            self.assertTrue(lessons_learned_path(td).is_file())
            self.assertEqual(s1["scrap_count"], 1)
            self.assertGreaterEqual(s1["repeated_mistakes"][0]["count"], 2)

            # Second scrap run accumulates memory AND computes delta vs Run #1
            rep3 = parse_verification_bugs(
                'File "fc.py", line 12\nImportError: cannot import name "PinMap"\nValueError: invalid voltage rail',
                task_id="t7",
                passed=False,
            )
            s2 = write_scrap_report(
                td,
                "t7",
                reason="Retry budget exhausted (5/5)",
                endpoint="asus-tuf",
                model="gemma4:12b",
                attempts=5,
                retry_budget=5,
                bug_history=[2, 1, 1, 1, 1],
                attempt_reports=[rep3],
                task_title="FC power and boot",
            )
            self.assertEqual(s2["scrap_count"], 2)
            self.assertEqual(len(s2["runs"]), 2)
            self.assertEqual(len(s2["endpoints_tried"]), 2)
            cmp_d = s2["runs"][1]["comparison_with_prev"]
            self.assertTrue(any("PinMap" in x for x in cmp_d["persisted_from_prev"]))
            self.assertTrue(any("dshot" in x for x in cmp_d["resolved_from_prev"]))
            self.assertTrue(any("voltage rail" in x for x in cmp_d["new_in_this_run"]))
            md_txt = scrap_report_md_path(td, "t7").read_text(encoding="utf-8")
            self.assertIn("Scrap #1", md_txt)
            self.assertIn("Scrap #2", md_txt)
            self.assertIn("Resolved vs Previous Scrap", md_txt)
            self.assertIn("Persisted (Still Looping)", md_txt)
            loaded = load_scrap_report(td, "t7")
            self.assertEqual(loaded["scrap_count"], 2)

            # Prompt injection contains task's own scrap memory AND another task sees workspace lessons
            prompt_t7 = format_scrap_memory_for_prompt(loaded)
            self.assertIn("PREVIOUS SCRAPPED ATTEMPT(S)", prompt_t7)
            self.assertIn("PinMap", prompt_t7)
            self.assertIn("DO NOT REPEAT", prompt_t7)

            ws_lessons_for_t8 = load_workspace_lessons(td, exclude_task_id="t8")
            self.assertTrue(any("PinMap" in x["actual"] for x in ws_lessons_for_t8))
            prompt_t8 = format_scrap_memory_for_prompt({}, workspace_lessons=ws_lessons_for_t8)
            self.assertIn("WORKSPACE-WIDE REMEMBERED PITFALLS", prompt_t8)

    def test_same_endpoint_series_priority_queue(self):
        import time
        from unittest.mock import patch
        from mcp_server.pipeline_runner import PipelineRunner
        from orchestrator.fleet_client import FleetClient

        with tempfile.TemporaryDirectory() as td:
            st = FleetStateStore(state_path=Path(td) / "state.json")
            client = FleetClient(state_store=st)
            ps = PlanStore(td)
            ps.save_plan(
                title="Series Priority Test",
                summary="3 tasks on same endpoint run in priority order without failing",
                tasks=[
                    {"id": "t1", "title": "First", "instruction": "a", "target_files": ["a.txt"], "verify_cmd": "test -s a.txt"},
                    {"id": "t2", "title": "Second", "instruction": "b", "target_files": ["b.txt"], "verify_cmd": "test -s b.txt"},
                    {"id": "t3", "title": "Third", "instruction": "c", "target_files": ["c.txt"], "verify_cmd": "test -s c.txt"},
                ],
                checklist=[],
            )
            # Assign all 3 to openai -> auto-assigns P1, P2, P3
            ps.set_task_assignment("t1", "openai")
            ps.set_task_assignment("t2", "openai")
            ps.set_task_assignment("t3", "openai")
            p_auto = {t["id"]: t.get("priority") for t in ps.load_plan()["tasks"]}
            self.assertEqual(p_auto, {"t1": 1, "t2": 2, "t3": 3})

            # Reprioritize: t3 first (P1), t1 second (P2), t2 third (P3)
            ps.set_task_assignment("t3", "openai", priority=1)
            ps.set_task_assignment("t1", "openai", priority=2)
            ps.set_task_assignment("t2", "openai", priority=3)

            exec_order: list[str] = []
            concurrent_peak = {"cur": 0, "max": 0}

            def fake_peer(task, ep, ws, store=None, **_kw):
                concurrent_peak["cur"] += 1
                concurrent_peak["max"] = max(concurrent_peak["max"], concurrent_peak["cur"])
                exec_order.append(task["id"])
                time.sleep(0.08)
                for rel in task.get("target_files") or []:
                    Path(ws, rel).write_text("ok\n")
                concurrent_peak["cur"] -= 1
                return {"status": "passed", "model": "gpt-6.3-astra"}

            with patch("mcp_server.server._dispatch_openai_peer", side_effect=fake_peer):
                runner = PipelineRunner(td, client=client)
                runner.start()
                t0 = time.monotonic()
                while runner.is_running() and time.monotonic() - t0 < 8.0:
                    time.sleep(0.05)
                runner.stop()

            self.assertEqual(exec_order, ["t3", "t1", "t2"])
            self.assertEqual(concurrent_peak["max"], 1)
            statuses = {t["id"]: t["status"] for t in ps.load_plan()["tasks"]}
            self.assertEqual(statuses, {"t1": "passed", "t2": "passed", "t3": "passed"})

    def test_replan_failed_task_splits_and_rewires_dag(self):
        import json
        from mcp_server.replanner import analyze_and_replan_task
        from mcp_server.verify_report import parse_verification_bugs, write_scrap_report
        from orchestrator.fleet_client import FleetClient

        with tempfile.TemporaryDirectory() as td:
            st = FleetStateStore(state_path=Path(td) / "state.json")
            client = FleetClient(state_store=st)
            ps = PlanStore(td)
            ps.save_plan(
                title="FC Schematic Split",
                summary="Build FlightController & ESC schematics",
                tasks=[
                    {"id": "t1", "title": "Audit", "instruction": "audit", "target_files": ["a.md"], "phase_id": "p1"},
                    {"id": "t2", "title": "Monolithic FC", "instruction": "huge task", "target_files": ["fc.kicad_sch"], "depends_on": ["t1"], "phase_id": "p2", "role": "pcb"},
                    {"id": "t3", "title": "Final ERC", "instruction": "erc", "target_files": ["erc.txt"], "depends_on": ["t2"], "phase_id": "p3"},
                ],
                checklist=[
                    {"id": "c1", "description": "Audit", "verify_cmd": "test -s a.md", "task_id": "t1"},
                    {"id": "c2", "description": "FC", "verify_cmd": "test -s fc.kicad_sch", "task_id": "t2"},
                    {"id": "c3", "description": "ERC", "verify_cmd": "test -s erc.txt", "task_id": "t3"},
                ],
            )
            rep = parse_verification_bugs("TimeoutError: schematic too large to generate in one shot", "t2")
            write_scrap_report(td, "t2", reason="Max retry limit reached (20/20)", endpoint="deepseek", attempts=20, retry_budget=20, attempt_reports=[rep], task_title="Monolithic FC", role="pcb")

            seen_prompt = {}

            def fake_invoke(ep_id, sys_msg, user_msg, ws, fc):
                seen_prompt["ep"] = ep_id
                seen_prompt["user"] = user_msg
                proposal = {
                    "analysis": "Monolithic schematic timed out; split into power sheet then MCU sheet.",
                    "strategy": "split_subtasks",
                    "tasks": [
                        {"id": "t2a", "title": "FC Power Sheet", "role": "pcb", "instruction": "Create power sheet", "target_files": ["fc_power.kicad_sch"], "verify_cmd": "test -s fc_power.kicad_sch", "complexity": "low", "depends_on": []},
                        {"id": "t2b", "title": "FC MCU Sheet", "role": "pcb", "instruction": "Create MCU sheet", "target_files": ["fc_mcu.kicad_sch"], "verify_cmd": "test -s fc_mcu.kicad_sch", "complexity": "medium", "depends_on": ["t2a"]},
                    ],
                    "checklist": [
                        {"id": "c2a", "description": "Power sheet exists", "verify_cmd": "test -s fc_power.kicad_sch", "task_id": "t2a"},
                        {"id": "c2b", "description": "MCU sheet exists", "verify_cmd": "test -s fc_mcu.kicad_sch", "task_id": "t2b"},
                    ],
                }
                return "```json\n" + json.dumps(proposal) + "\n```", "gpt-6.3-astra"

            res = analyze_and_replan_task(
                td, "t2", "openai", client=client, user_guidance="Split power and MCU", apply_immediately=True, invoke_fn=fake_invoke
            )
            self.assertTrue(res["ok"] and res["applied"])
            self.assertEqual(seen_prompt["ep"], "openai")
            self.assertIn("TimeoutError: schematic too large", seen_prompt["user"])
            self.assertIn("Split power and MCU", seen_prompt["user"])

            plan_after = ps.load_plan()
            by_id = {t["id"]: t for t in plan_after["tasks"]}
            # Old task t2 is preserved inline as lineage history (`split`), NOT deleted
            self.assertIn("t2", by_id)
            self.assertEqual(by_id["t2"]["status"], "split")
            self.assertEqual(by_id["t2"]["split_into"], ["t2a", "t2b"])
            self.assertIn("t2a", by_id)
            self.assertIn("t2b", by_id)
            # t2a inherits upstream t1; t2b depends on t2a; downstream t3 rewires from t2 -> t2b!
            self.assertEqual(by_id["t2a"]["depends_on"], ["t1"])
            self.assertEqual(by_id["t2b"]["depends_on"], ["t2a"])
            self.assertEqual(by_id["t3"]["depends_on"], ["t2b"])
            active_cids = {c["id"] for c in plan_after["checklist"] if c.get("status") != "archived"}
            archived_cids = {c["id"] for c in plan_after["checklist"] if c.get("status") == "archived"}
            self.assertNotIn("c2", active_cids)
            self.assertIn("c2", archived_cids)
            self.assertIn("c2a", active_cids)
            self.assertIn("c2b", active_cids)

    def test_pcb_design_template_audit_and_replan_guidance(self):
        from mcp_server.pcb_template import audit_pcb_plan, domain_replan_guidance, is_cad_blender_task, is_pcb_task
        from mcp_server.replanner import build_replan_prompt

        raw_sch_task = {"id": "t8", "title": "FC Peripherals", "role": "pcb", "target_files": ["FC/Peripherals.kicad_sch"]}
        py_builder_task = {"id": "t8a", "title": "FC Peripherals Builder", "role": "pcb", "target_files": ["scripts/gen_sch_peripherals.py", "FC/Peripherals.kicad_sch"]}
        cad_task = {"id": "t9", "title": "Case Shell", "role": "cad", "target_files": ["scripts/cad_case.py"]}
        code_task = {"id": "t10", "title": "API Auth", "role": "coding", "target_files": ["src/auth.py"]}

        self.assertTrue(is_pcb_task(raw_sch_task))
        self.assertTrue(is_cad_blender_task(cad_task))
        adv_bad = audit_pcb_plan([raw_sch_task])
        self.assertTrue(any("Python builder script" in w for w in adv_bad))
        adv_good = audit_pcb_plan([py_builder_task])
        self.assertEqual(adv_good, [])

        self.assertIn("PCB DESIGN AUTOMATION RULES", domain_replan_guidance(raw_sch_task))
        self.assertIn("CAD & BLENDER 3D AUTOMATION RULES", domain_replan_guidance(cad_task))
        self.assertIn("CODING & ARCHITECTURE AUTOMATION RULES", domain_replan_guidance(code_task))

        _sys, user_p = build_replan_prompt({"title": "FC", "summary": "FC board"}, raw_sch_task, {})
        self.assertIn("PCB DESIGN AUTOMATION RULES", user_p)
        self.assertIn("gen_sch_", user_p)

    def test_model_aware_effort_options_and_sanitization(self):
        from orchestrator.state import sanitize_effort_for_model, supported_efforts_for_model

        # NVIDIA per-model exact variants
        self.assertEqual(
            supported_efforts_for_model("nemotron", "nvidia/nemotron-3.5-lightning-30b-a3b"),
            ["default", "high", "max"],
        )
        self.assertEqual(
            supported_efforts_for_model("nemotron", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
            ["default", "low", "high"],
        )
        self.assertEqual(supported_efforts_for_model("nemotron", "qwen/qwen4-35b-a3b"), ["default"])
        self.assertEqual(supported_efforts_for_model("nemotron", "z-ai/glm-5.3-flash"), ["default"])
        self.assertEqual(sanitize_effort_for_model("nemotron", "z-ai/glm-5.3-flash", "max"), "")
        self.assertEqual(sanitize_effort_for_model("nemotron", "nvidia/nemotron-3.5-lightning-30b-a3b", "max"), "max")
        self.assertEqual(sanitize_effort_for_model("nemotron", "nvidia/nemotron-3.5-lightning-30b-a3b", "medium"), "")

        # OpenAI supports all 6
        self.assertEqual(
            supported_efforts_for_model("openai", "gpt-6.3-astra"),
            ["default", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertEqual(sanitize_effort_for_model("openai", "gpt-6.3-astra", "max"), "max")

        # Antigravity: default has no 'max' (clamps to 'xhigh'), fixed-tier models lock to ['default']
        self.assertEqual(
            supported_efforts_for_model("antigravity", "default (agy)"),
            ["default", "low", "medium", "high", "xhigh"],
        )
        self.assertEqual(sanitize_effort_for_model("antigravity", "default (agy)", "max"), "xhigh")
        self.assertEqual(supported_efforts_for_model("antigravity", "gemini-4-neon-high"), ["default"])
        self.assertEqual(sanitize_effort_for_model("antigravity", "gemini-4-neon-high", "xhigh"), "")

    def test_context_truncation_and_infra_error_detection(self):
        from mcp_server.executor import assess_context_truncation
        from mcp_server.verify_report import error_signature, is_infra_delivery_error

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "small.txt").write_text("hello", encoding="utf-8")
            (ws / "huge.txt").write_text("x" * 30000, encoding="utf-8")
            (ws / "dropped.txt").write_text("y" * 5000, encoding="utf-8")
            ok_chk = assess_context_truncation(ws, [], ["small.txt"])
            self.assertFalse(ok_chk["truncated"])
            bad_chk = assess_context_truncation(ws, [], ["huge.txt", "dropped.txt"])
            self.assertTrue(bad_chk["truncated"])
            self.assertIn("huge.txt", bad_chk["truncated_files"])

        self.assertTrue(is_infra_delivery_error("opencode run timed out (180s) for nvidia/x"))
        self.assertTrue(is_infra_delivery_error("REASONING_BUDGET_EXHAUSTED: finish_reason=length"))
        self.assertTrue(is_infra_delivery_error("Missing target file blocks: scripts/foo.py"))
        self.assertFalse(is_infra_delivery_error("AssertionError: expected 12V got 5V"))

        s1 = error_signature({"bugs": [{"actual": "opencode run timed out (180s) attempt #1"}]})
        s2 = error_signature({"bugs": [{"actual": "opencode run timed out (180s) attempt #2"}]})
        self.assertEqual(s1, s2)

    def test_repeated_failure_diagnosis_llm_and_fallback(self):
        from mcp_server.replanner import diagnose_repeated_failure
        from mcp_server.verify_report import load_diagnosis_report
        from orchestrator.fleet_client import FleetClient

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            st = FleetStateStore(state_path=ws / "state.json")
            fc = FleetClient(state_store=st)
            task = {
                "id": "t11",
                "title": "ESC Channel",
                "instruction": "Generate AM32 channel",
                "target_files": ["scripts/gen_sch_esc_channel.py"],
                "context_files": [],
                "verify_cmd": "python3 scripts/gen_sch_esc_channel.py --verify",
            }
            seen = {}

            def fake_diag_invoke(ep, sys_m, usr_m, _ws, _fc):
                seen["ep"] = ep
                return json.dumps({
                    "category": "MISSING_CONTEXT",
                    "summary_bullets": ["Reference power script was truncated.", "Model exhausted thinking budget."],
                    "recommended_action": "SWITCH_ENDPOINT",
                    "suggested_fix": "Use OpenAI GPT or trim context_files.",
                }), "DeepSeek-V4.1-Flash-1214"

            diag = diagnose_repeated_failure(
                ws,
                task,
                endpoint_id="deepseek",
                trigger_kind="infra_2x",
                streak_count=2,
                recent_errors=["Missing target file blocks: scripts/gen_sch_esc_channel.py"],
                client=fc,
                invoke_fn=fake_diag_invoke,
            )
            self.assertEqual(seen["ep"], "deepseek")
            self.assertEqual(diag["category"], "MISSING_CONTEXT")
            self.assertEqual(diag["recommended_action"], "SWITCH_ENDPOINT")
            loaded = load_diagnosis_report(ws, "t11")
            self.assertEqual(loaded["category"], "MISSING_CONTEXT")
            self.assertEqual(len(loaded["summary_bullets"]), 2)

            # Fallback when endpoint itself timed out -> switches away from timed-out endpoint
            seen2 = {}

            def failing_invoke(ep, sys_m, usr_m, _ws, _fc):
                seen2["ep"] = ep
                raise RuntimeError("network down")

            diag2 = diagnose_repeated_failure(
                ws,
                task,
                endpoint_id="nemotron",
                trigger_kind="infra_2x",
                streak_count=2,
                recent_errors=["opencode run timed out (180s)"],
                client=fc,
                invoke_fn=failing_invoke,
            )
            self.assertNotEqual(seen2["ep"], "nemotron")
            self.assertEqual(diag2["category"], "ENDPOINT_LIMIT")
            self.assertTrue(diag2["summary_bullets"])

    def test_replan_injects_diagnosis_and_honors_recommended_endpoint(self):
        from mcp_server.planner import PlanStore
        from mcp_server.replanner import analyze_and_replan_task
        from mcp_server.verify_report import write_diagnosis_report
        from orchestrator.fleet_client import FleetClient

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            ps = PlanStore(ws)
            ps.save_plan(
                title="Replan Routing Test",
                summary="Verify diagnosis injection and endpoint rerouting",
                tasks=[
                    {
                        "id": "t5",
                        "title": "Build FC libs",
                        "instruction": "Build 7 files",
                        "target_files": ["a.py"],
                        "assigned_endpoints": ["nemotron"],
                        "verify_cmd": "true",
                    }
                ],
                checklist=[{"id": "c5", "description": "chk", "verify_cmd": "true", "task_id": "t5"}],
            )
            write_diagnosis_report(
                ws,
                "t5",
                {
                    "category": "ENDPOINT_LIMIT",
                    "recommended_action": "SWITCH_ENDPOINT",
                    "summary_bullets": ["nemotron timed out 2x at 180s"],
                    "suggested_fix": "Split and route to openai",
                },
            )
            st = FleetStateStore(state_path=ws / "state.json")
            fc = FleetClient(state_store=st)
            seen = {}

            def fake_invoke(ep, sys_m, usr_m, _ws, _fc):
                seen["usr"] = usr_m
                return json.dumps({
                    "analysis": "nemotron timed out; split and route to openai + deepseek",
                    "strategy": "split_subtasks",
                    "tasks": [
                        {
                            "id": "t5a",
                            "title": "Resolve mapping",
                            "role": "pcb",
                            "assigned_endpoint": "openai",
                            "endpoint_reason": "Agentic CLI avoids timeout",
                            "instruction": "Resolve mapping",
                            "target_files": ["scripts/resolve.py"],
                            "context_files": [],
                            "verify_cmd": "true",
                            "complexity": "medium",
                            "depends_on": [],
                        },
                        {
                            "id": "t5b",
                            "title": "Build sym lib",
                            "role": "coding",
                            "assigned_endpoint": "deepseek",
                            "endpoint_reason": "Fast 1-file Python builder",
                            "instruction": "Build sym lib",
                            "target_files": ["scripts/build.py"],
                            "context_files": [],
                            "verify_cmd": "true",
                            "complexity": "medium",
                            "depends_on": ["t5a"],
                        },
                    ],
                }), "gpt-6.3-astra"

            res = analyze_and_replan_task(
                ws, "t5", "openai", client=fc, apply_immediately=True, invoke_fn=fake_invoke
            )
            self.assertTrue(res["ok"] and res["applied"])
            self.assertIn("AI ROOT-CAUSE DIAGNOSIS", seen["usr"])
            self.assertIn("FLEET CAPABILITY MANIFEST", seen["usr"])
            by_id = {t["id"]: t for t in ps.load_plan()["tasks"]}
            self.assertEqual(by_id["t5a"]["assigned_endpoints"], ["openai"])
            self.assertEqual(by_id["t5b"]["assigned_endpoints"], ["deepseek"])
            self.assertEqual(by_id["t5a"]["endpoint_reason"], "Agentic CLI avoids timeout")

    def test_audit_bug_fixes_verify_timeout_rollback_and_guards(self):
        from mcp_server.executor import _run_verify, parse_verify_timeout
        from mcp_server.pipeline_runner import PipelineRunner
        from mcp_server.verify_report import (
            format_scrap_memory_for_prompt,
            parse_verification_bugs,
        )
        from orchestrator.fleet_client import FleetClient

        # 1. parse_verify_timeout honors explicit timeout <N>s hints
        self.assertGreaterEqual(parse_verify_timeout("timeout 180s python3 foo.py"), 180)
        self.assertGreaterEqual(parse_verify_timeout("timeout 120s python3 a.py && timeout 45s python3 b.py"), 120)

        # 2. _run_verify rolls back ONLY declared target files on failure (never wipes sibling files from parallel tasks)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "scripts").mkdir()
            (ws / "scripts" / "keep.py").write_text("ok = True\n", encoding="utf-8")
            ok, _out = _run_verify(
                ws,
                {"scripts/gen.py": "open('scripts/stale_side_effect.txt','w').write('bad')\nraise SystemExit(1)\n"},
                "python3 scripts/gen.py",
            )
            self.assertFalse(ok)
            self.assertFalse((ws / "scripts" / "gen.py").exists())
            self.assertTrue((ws / "scripts" / "stale_side_effect.txt").exists())
            self.assertTrue((ws / "scripts" / "keep.py").is_file())

        # 3. parse_verification_bugs captures KiCad/EDA violations & unconnected pins
        rep = parse_verification_bugs(
            "ERC violation: unconnected pin U1.4\nUnresolved symbol Lib:Foo",
            task_id="t9",
            passed=False,
        )
        self.assertEqual(rep["bug_count"], 2)

        # 4. format_scrap_memory_for_prompt filters transient infra noise when real code bugs exist
        mem = format_scrap_memory_for_prompt({
            "scrap_count": 2,
            "endpoints_tried": ["nemotron", "deepseek"],
            "latest_reason": "max retries",
            "repeated_mistakes": [
                {"severity": "medium", "location": "", "actual": "Variant unavailable for glm-5.3-flash: max", "avoidance_rule": "fix", "count": 5},
                {"severity": "high", "location": "gen.py:10", "actual": "KeyError: 'VDD'", "avoidance_rule": "check pin dict", "count": 2},
            ],
        })
        self.assertIn("KeyError: 'VDD'", mem)
        self.assertNotIn("Variant unavailable", mem)

        # 5. PipelineRunner abort_task keeps generation alive briefly for graceful handoff (watchdog bumps it only on force-abort)
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            st = FleetStateStore(state_path=ws / "state.json")
            fc = FleetClient(state_store=st)
            pr = PipelineRunner(ws, client=fc)
            self.assertFalse(pr._is_stale_gen("t1", 0))
            pr.abort_task("t1")
            self.assertTrue(pr._get_abort_evt("t1").is_set())
            self.assertFalse(pr._is_stale_gen("t1", 0))

    def test_capabilities_manifest_plan_analyzer_and_auto_replan(self):
        from mcp_server.capabilities import build_live_capability_manifest, format_capabilities_for_prompt, load_skill_capabilities
        from mcp_server.plan_analyzer import analyze_and_refine_plan, audit_plan_against_capabilities
        from mcp_server.pipeline_runner import PipelineRunner
        from mcp_server.planner import PlanStore
        from orchestrator.fleet_client import FleetClient

        # 1. All 3 skill CAPABILITIES.json manifests load cleanly
        skills = load_skill_capabilities()
        for k in ("pcb-design", "cad-blender", "coding-architecture"):
            self.assertIn(k, skills)
            self.assertTrue(skills[k].get("supported_actions"))
            self.assertTrue(skills[k].get("unsupported_actions"))

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            st = FleetStateStore(state_path=ws / "state.json")
            st.update(
                auto_replan_enabled=True,
                infra_diag_threshold=3,
                same_error_diag_threshold=6,
                max_auto_replan_depth=2,
                replan_endpoint="openai",
                replan_model="gpt-6.3-astra",
            )
            r_st = st.read()
            self.assertEqual(r_st["infra_diag_threshold"], 3)
            self.assertEqual(r_st["same_error_diag_threshold"], 6)
            self.assertEqual(r_st["max_auto_replan_depth"], 2)
            self.assertEqual(r_st["replan_endpoint"], "openai")
            self.assertEqual(r_st["replan_model"], "gpt-6.3-astra")

            fc = FleetClient(state_store=st)
            manifest = build_live_capability_manifest(fc, include_local_probe=False)
            self.assertIn("FLEET CAPABILITY MANIFEST", format_capabilities_for_prompt(manifest))

            # 2. Planning Analysis catches raw .kicad_sch, >2 targets, hardware-only step, and direct-HTTP mismatch
            ps = PlanStore(ws)
            (ws / "big.txt").write_text("x" * 16000, encoding="utf-8")
            ps.save_plan(
                title="PCB Cap Test",
                summary="Test capability audit",
                tasks=[
                    {
                        "id": "t1",
                        "title": "Raw sch",
                        "role": "pcb",
                        "instruction": "Generate schematic and test on live oscilloscope",
                        "target_files": ["FC/Power.kicad_sch", "a.txt", "b.txt"],
                        "context_files": ["big.txt"],
                        "assigned_endpoints": ["deepseek"],
                        "verify_cmd": "",
                    }
                ],
                checklist=[],
            )
            audit = audit_plan_against_capabilities(ws, ps.load_plan(), manifest, client=fc)
            codes = {f["code"] for f in audit["findings"]}
            self.assertIn("UNSUPPORTED_CAPABILITY", codes)
            self.assertIn("OVERSIZED_TARGETS", codes)
            self.assertIn("RAW_KICAD_SCH", codes)
            self.assertIn("MISSING_VERIFY_CMD", codes)
            self.assertIn("ENDPOINT_CAPABILITY_MISMATCH", codes)
            self.assertLess(audit["feasibility_score"], 50)

            rep = analyze_and_refine_plan(ws, client=fc, use_llm=False, auto_apply_refinements=False)
            self.assertTrue(Path(rep["report_path"]).is_file())

            # 3. Autonomous AI Replan applies split + increments replan_depth + writes AUTO_REPLAN_LOG.md
            pr = PipelineRunner(ws, client=fc)

            def fake_auto_invoke(ep, sys_m, usr_m, _ws, _fc):
                return json.dumps({
                    "analysis": "Split raw schematic into Python builder",
                    "strategy": "split_subtasks",
                    "tasks": [
                        {
                            "id": "t1a",
                            "title": "Builder script",
                            "role": "pcb",
                            "assigned_endpoint": "openai",
                            "endpoint_reason": "Agentic CLI",
                            "instruction": "Write scripts/gen_power.py",
                            "target_files": ["scripts/gen_power.py"],
                            "context_files": [],
                            "verify_cmd": "true",
                            "complexity": "low",
                            "depends_on": [],
                        }
                    ],
                }), "gpt-6.3-astra"

            # Replan-as-Last-Resort guardrail: ENDPOINT_LIMIT must NOT auto-replan
            blocked_ep = pr._maybe_auto_replan(
                ps.load_plan()["tasks"][0],
                trigger_reason="infra_3x (ENDPOINT_LIMIT)",
                failed_ep="deepseek",
                diag_category="ENDPOINT_LIMIT",
                invoke_fn=fake_auto_invoke,
            )
            self.assertFalse(blocked_ep)

            # TOO_COMPLEX with 0 open issues DOES auto-replan
            did_replan = pr._maybe_auto_replan(
                ps.load_plan()["tasks"][0],
                trigger_reason="max_retries (TOO_COMPLEX)",
                failed_ep="deepseek",
                diag_category="TOO_COMPLEX",
                invoke_fn=fake_auto_invoke,
            )
            self.assertTrue(did_replan)
            tasks_after = ps.load_plan()["tasks"]
            t1_old = next(t for t in tasks_after if t["id"] == "t1")
            self.assertIn(t1_old["status"], ("superseded", "split"))
            t1a = next(t for t in tasks_after if t["id"] == "t1a")
            self.assertEqual(t1a["id"], "t1a")
            self.assertEqual(t1a["replan_depth"], 1)
            self.assertTrue(t1a["auto_replanned"])
            self.assertTrue((ws / ".fleet" / "reports" / "AUTO_REPLAN_LOG.md").is_file())

            # Depth cap blocks further auto-replan once max_auto_replan_depth reached
            st.update(max_auto_replan_depth=1)
            blocked = pr._maybe_auto_replan(
                t1a,
                trigger_reason="max_retries",
                failed_ep="openai",
                diag_category="TOO_COMPLEX",
                invoke_fn=fake_auto_invoke,
            )
            self.assertFalse(blocked)

    def test_audit_regressions(self) -> None:
        import concurrent.futures
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import io
        import os
        import stat
        import threading
        import urllib.error
        from unittest import mock

        from mcp_server.antigravity_bridge import _run_agy_cli
        from mcp_server.executor import _run_verify, safe_verify_env
        from mcp_server.pcb_template import is_pcb_task
        from mcp_server.pipeline_runner import PipelineRunner
        from mcp_server.planner import compute_task_waves
        from mcp_server import replanner
        from mcp_server.verify_report import diagnosis_report_path
        from node.node_agent import NodeController, make_handler
        from orchestrator.fleet_client import FleetClient
        from orchestrator.state import FleetStateStore

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()

            # 1. replanner uses find_agy_binary (no broken _find_agy_bin) end-to-end
            repl_src = Path(replanner.__file__).read_text(encoding="utf-8")
            self.assertNotIn("_find_agy_bin", repl_src)
            self.assertIn("find_agy_binary", repl_src)

            # 2. _run_agy_cli parses real stream-json output (verifies import json)
            fake_agy = Path(tmp) / "fake_agy.py"
            fake_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'type':'assistant','message':{'content':[{'type':'thinking','thinking':'ok'}]}}), flush=True)\n"
                "print(json.dumps({'type':'result','result':'AGY_OK','usage':{'input_tokens':5,'output_tokens':7}}), flush=True)\n",
                encoding="utf-8",
            )
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IXUSR)
            st_repl = FleetStateStore(state_path=Path(tmp) / "repl_state.json")
            fc_repl = FleetClient(state_store=st_repl, token="tok")
            with mock.patch("mcp_server.antigravity_bridge.find_agy_binary", return_value=str(fake_agy)):
                out = _run_agy_cli(str(fake_agy), "hello", "sys", 10.0, workspace=ws)
                r_out, _r_model = replanner._invoke_replan_endpoint("antigravity", "sys", "usr", ws, fc_repl)
            self.assertEqual(out, "AGY_OK")
            self.assertEqual(r_out, "AGY_OK")

            # 3. diagnosis_report_path rejects path traversal
            p_bad = diagnosis_report_path(ws, "../../etc/passwd")
            self.assertTrue(p_bad.resolve().is_relative_to((ws / ".fleet" / "reports").resolve()))
            self.assertNotIn("..", p_bad.name)

            # 4. safe_verify_env strips secret env vars
            with mock.patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "sk-secret",
                    "FLEET_NODE_TOKEN": "tok-secret",
                    "DB_PASSWORD": "pw",
                    "MY_CREDENTIAL": "cred",
                    "SSH_PRIVATE_KEY": "pk",
                    "APP_SECRET": "sec",
                    "PATH": os.environ.get("PATH", "/usr/bin"),
                },
                clear=False,
            ):
                senv = safe_verify_env()
                for k in ("OPENAI_API_KEY", "FLEET_NODE_TOKEN", "DB_PASSWORD", "MY_CREDENTIAL", "SSH_PRIVATE_KEY", "APP_SECRET"):
                    self.assertNotIn(k, senv)
                self.assertIn("PATH", senv)

            # 5. _run_verify never deletes sibling files in parent dir & rejects symlink target
            sibling = ws / "sibling_keep.txt"
            sibling.write_text("keep me", encoding="utf-8")
            ok_v, _ = _run_verify(ws, {"mod.py": "x = 1\n"}, "python3 -c 'import sys; sys.exit(1)'")
            self.assertFalse(ok_v)
            self.assertTrue(sibling.is_file())
            self.assertEqual(sibling.read_text(encoding="utf-8"), "keep me")
            self.assertFalse((ws / "mod.py").exists())
            outside = Path(tmp) / "outside.txt"
            outside.write_text("orig", encoding="utf-8")
            sym = ws / "sym_target.py"
            sym.symlink_to(outside)
            ok_sym, msg_sym = _run_verify(ws, {"sym_target.py": "x = 2\n"}, "true")
            self.assertFalse(ok_sym)
            self.assertIn("symlink", msg_sym.lower())
            self.assertEqual(outside.read_text(encoding="utf-8"), "orig")

            # 6. is_pcb_task word-boundary check (no false positives on substrings)
            self.assertFalse(is_pcb_task({"title": "Compute percentage", "instruction": "superclass coerce intercept"}))
            self.assertTrue(is_pcb_task({"title": "KiCad schematic review", "instruction": "run ERC and DRC"}))

            # 7. Concurrent FleetStateStore.update() with flock preserves all keys
            st_path = Path(tmp) / "state.json"
            store = FleetStateStore(state_path=st_path)
            def _writer(i: int) -> None:
                store.set_node_enabled(f"n{i}", True)
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_writer, range(24)))
            final = store.read()
            for i in range(24):
                self.assertTrue(final.get("enabled_nodes", {}).get(f"n{i}"))

            # 8. node_agent fails closed on empty token for remote caller & blocks loopback CSRF
            ctrl = NodeController("n1", "N1", state_dir=Path(tmp), token="", dry_run_systemctl=True)
            handler_cls = make_handler(ctrl)
            h_remote = handler_cls.__new__(handler_cls)
            h_remote.client_address = ("10.206.180.99", 5555)
            h_remote.headers = {}
            self.assertFalse(h_remote._authorized())
            h_local = handler_cls.__new__(handler_cls)
            h_local.client_address = ("127.0.0.1", 5555)
            h_local.headers = {"Origin": "https://evil.example", "Content-Type": "application/json"}
            self.assertFalse(h_local._loopback_csrf_ok())
            h_local.headers = {"Content-Type": "text/plain"}
            self.assertFalse(h_local._loopback_csrf_ok())
            h_local.headers = {"Content-Type": "application/json"}
            self.assertTrue(h_local._loopback_csrf_ok())

            # 9. FleetClient must NOT fall back to direct Ollama on HTTP 403/401
            ollama_hits = []
            class _FakeAgent(BaseHTTPRequestHandler):
                def log_message(self, *args): return
                def do_POST(self):
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json")
                    body = b'{"ok": false, "error": "Orchestrator control is disabled"}'
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            class _FakeOllama(BaseHTTPRequestHandler):
                def log_message(self, *args): return
                def do_POST(self):
                    ollama_hits.append(self.path)
                    self.send_response(200)
                    self.end_headers()
            a_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAgent)
            o_srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOllama)
            threading.Thread(target=a_srv.serve_forever, daemon=True).start()
            threading.Thread(target=o_srv.serve_forever, daemon=True).start()
            try:
                fcfg = Path(tmp) / "fleet.json"
                fcfg.write_text(json.dumps({"nodes": [{"id": "t1", "name": "T1", "ip": "127.0.0.1", "agent_port": a_srv.server_port, "ollama_port": o_srv.server_port, "is_local": True}]}), encoding="utf-8")
                fc = FleetClient(fleet_config_path=fcfg, state_store=store, token="tok")
                r_sw = fc.node_action("t1", "switch_model", model="qwen3:14b")
                r_un = fc.node_action("t1", "unload_model", model="qwen3:14b")
                self.assertFalse(r_sw.get("ok"))
                self.assertFalse(r_un.get("ok"))
                self.assertEqual(ollama_hits, [])
            finally:
                a_srv.shutdown(); a_srv.server_close()
                o_srv.shutdown(); o_srv.server_close()

            # 10. Cycle detection & stale generation check
            cyc = compute_task_waves([
                {"id": "a", "depends_on": ["b"]},
                {"id": "b", "depends_on": ["a"]},
            ])
            self.assertTrue(bool(cyc["cycles"]))
            pr = PipelineRunner(ws, client=FleetClient(state_store=store))
            pr._task_run_gen["t1"] = 2
            self.assertTrue(pr._is_stale_gen("t1", 1))
            self.assertFalse(pr._is_stale_gen("t1", 2))

            # 11. Headless Qt instantiation of EditTaskPromptDialog & PlanAnalysisDialog (BOARD_STYLE fixed)
            prev_qpa = os.environ.get("QT_QPA_PLATFORM")
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            try:
                from PySide6 import QtWidgets as W
                from mcp_server.planner import PlanStore
                from orchestrator.pipeline_board import EditTaskPromptDialog, PlanAnalysisDialog
                app = W.QApplication.instance() or W.QApplication([])
                ps = PlanStore(ws)
                ps.save_plan("t", "s", [{"id": "t1", "title": "A", "role": "coding", "instruction": "do", "target_files": ["a.py"], "verify_cmd": "true"}], [])
                d1 = EditTaskPromptDialog(ws, "t1")
                d2 = PlanAnalysisDialog(ws, FleetClient(state_store=store))
                self.assertIsNotNone(d1)
                self.assertIsNotNone(d2)
                d1.close()
                d2.close()
                app.processEvents()
            finally:
                if prev_qpa is None:
                    os.environ.pop("QT_QPA_PLATFORM", None)
                else:
                    os.environ["QT_QPA_PLATFORM"] = prev_qpa

    def test_issue_first_ladder_and_resolution(self) -> None:
        from mcp_server.issues import (
            IssueStore,
            error_type_pill,
            parse_issue_block,
            should_allow_auto_replan,
        )
        from mcp_server.pipeline_runner import PipelineRunner
        from mcp_server.planner import PlanStore
        from mcp_server.server import handle_tool_call
        from mcp_server.executor import FleetExecutor
        from orchestrator.fleet_client import FleetClient
        from orchestrator.state import FleetStateStore

        # 1. parse_issue_block ignores drafts inside <think> and parses real blocks
        raw_think_only = "<think>\n===ISSUE===\ntype: FATAL_CONFLICT\ntitle: ignore\n===END_ISSUE===\n</think>\nnormal"
        self.assertIsNone(parse_issue_block(raw_think_only))
        raw_real = (
            "<think>checking...</think>\n"
            "===ISSUE===\n"
            "type: MISSING_REFERENCE\n"
            "severity: blocker\n"
            "title: Missing ESP32-C5 pinout\n"
            "needed: Attach esp32-c5-wroom-1 datasheet\n"
            "default_suggestion: Use reference/repos/OLIMEX-ESP32-C5-DevKit-Lipo\n"
            "===END_ISSUE==="
        )
        parsed = parse_issue_block(raw_real)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["type"], "MISSING_REFERENCE")
        self.assertEqual(parsed["severity"], "blocker")
        self.assertIn("Missing ESP32-C5", parsed["title"])
        self.assertEqual(error_type_pill("MISSING_REFERENCE")[0], "REF")

        # 2. Strict Replan-as-Last-Resort guardrail
        for blocked_cat in (
            "MISSING_INPUT",
            "MISSING_REFERENCE",
            "MISSING_STEP",
            "AMBIGUOUS_PROMPT",
            "CODE_BUG",
            "VERIFY_FAILED",
            "INFRA",
            "ENDPOINT_LIMIT",
            "FATAL_CONFLICT",
            "TOOL_OR_MCP_MISSING",
        ):
            self.assertFalse(should_allow_auto_replan(blocked_cat, open_issue_count=0), blocked_cat)
        self.assertTrue(should_allow_auto_replan("TOO_COMPLEX", open_issue_count=0))
        self.assertFalse(should_allow_auto_replan("TOO_COMPLEX", open_issue_count=1))

        # 3. IssueStore + MCP tools pause/resume without wiping prior work
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            st = FleetStateStore(state_path=Path(tmp) / "state.json")
            fc = FleetClient(state_store=st, token="tok")
            ex = FleetExecutor(fc)
            ps = PlanStore(ws)
            ps.save_plan("P", "S", [{"id": "t1", "title": "C5", "role": "pcb", "instruction": "wire", "target_files": ["a.py"], "verify_cmd": "true"}], [])

            r_raise = handle_tool_call("fleet_raise_issue", {
                "workspace_dir": str(ws),
                "task_id": "t1",
                "type": "MISSING_REFERENCE",
                "title": "Need C5 pinout",
                "needed": "Provide datasheet",
                "default_suggestion": "Use Olimex reference",
            }, fc, ex)
            self.assertTrue(r_raise["ok"])
            iid = r_raise["issue"]["id"]
            self.assertTrue(Path(r_raise["issues_md"]).is_file())
            t1 = ps.load_plan()["tasks"][0]
            self.assertEqual(t1["status"], "needs_input")
            self.assertEqual(t1["error_type"], "MISSING_REFERENCE")
            self.assertEqual(t1["open_issue_count"], 1)

            # PipelineRunner MUST NOT auto-replan when an open issue exists even for TOO_COMPLEX
            pr = PipelineRunner(ws, client=fc)
            self.assertFalse(pr._maybe_auto_replan(t1, trigger_reason="max_retries", failed_ep="openai", diag_category="TOO_COMPLEX"))

            # Resolve via accept_default + attached file -> resumes task as pending and injects context
            r_res = handle_tool_call("fleet_resolve_issue", {
                "workspace_dir": str(ws),
                "issue_id": iid,
                "accept_default": True,
                "attached_files": ["reference/datasheets/esp32-c5_datasheet_en.pdf"],
                "resume_task": True,
            }, fc, ex)
            self.assertTrue(r_res["ok"])
            t1_after = ps.load_plan()["tasks"][0]
            self.assertEqual(t1_after["status"], "pending")
            self.assertEqual(t1_after["open_issue_count"], 0)
            prompt_ctx = IssueStore(ws).format_resolved_issues_for_prompt("t1")
            self.assertIn("Use Olimex reference", prompt_ctx)
            self.assertIn("esp32-c5_datasheet_en.pdf", prompt_ctx)

    def test_benchmark_improvements_strict_model_format_retry_and_erc_gates(self) -> None:
        from mcp_server.executor import FleetExecutor
        from mcp_server.pipeline_runner import run_pcb_final_acceptance_gate
        from mcp_server.plan_analyzer import audit_plan_against_capabilities, audit_verify_cmd_strength

        # 1. Weak verify_cmd linting + multi-sheet final ERC gate detection
        weak_csv = {"id": "bom", "target_files": ["bom/BOM.csv"], "verify_cmd": "test -s bom/BOM.csv"}
        self.assertEqual(audit_verify_cmd_strength(weak_csv, "pcb-design")[0]["code"], "WEAK_VERIFY_CMD")
        weak_py = {"id": "common", "target_files": ["scripts/sch.py"], "verify_cmd": "python3 -m py_compile scripts/sch.py"}
        self.assertEqual(audit_verify_cmd_strength(weak_py, "pcb-design")[0]["code"], "WEAK_VERIFY_CMD")
        weak_sch = {"id": "P4", "target_files": ["scripts/gen_sch_p4.py"], "verify_cmd": "python3 scripts/gen_sch_p4.py"}
        self.assertEqual(audit_verify_cmd_strength(weak_sch, "pcb-design")[0]["code"], "WEAK_VERIFY_CMD")
        strong_sch = {
            "id": "P4",
            "target_files": ["scripts/gen_sch_p4.py"],
            "verify_cmd": "python3 scripts/gen_sch_p4.py && kicad-cli sch export netlist schematics/P4.kicad_sch -o /tmp/P4.net",
        }
        self.assertEqual(audit_verify_cmd_strength(strong_sch, "pcb-design"), [])

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            draft = {
                "tasks": [
                    {"id": "s1", "role": "pcb", "target_files": ["scripts/gen_sch_power.py"], "verify_cmd": "python3 scripts/gen_sch_power.py && kicad-cli sch export netlist schematics/Power.kicad_sch"},
                    {"id": "s2", "role": "pcb", "target_files": ["scripts/gen_sch_p4.py"], "verify_cmd": "python3 scripts/gen_sch_p4.py && kicad-cli sch export netlist schematics/P4.kicad_sch"},
                ]
            }
            audit = audit_plan_against_capabilities(ws, draft, manifest={"cli_tools": {"kicad-cli": True}, "enabled_domains": {"pcb": True}, "endpoints": []})
            self.assertIn("MISSING_FINAL_ERC_GATE", {f["code"] for f in audit["findings"]})

            # 2. strict_model=True never rotates to another installed model
            class _FakeClient:
                def __init__(self):
                    self.store = None
                def get_all_nodes(self):
                    return [{
                        "id": "n1",
                        "name": "echo_point",
                        "online": True,
                        "enabled_by_user": True,
                        "ollama_status": "active",
                        "orchestrator_control_enabled": True,
                        "agent_online": False,
                        "installed_models": ["qwen3:14b", "nemotron-cascade-2:30b"],
                        "loaded_models": ["nemotron-cascade-2:30b"],
                        "ollama_url": "http://127.0.0.1:11434",
                    }]
                def node_action(self, *a, **kw):
                    pass

            calls: list[str] = []
            def _chat(_node, model, messages, _timeout):
                calls.append(model)
                if len(calls) == 1:
                    return "Sure, here is an explanation with no code fences or file markers."
                return "===FILE: hello.py===\nprint('ok')\n===END_FILE===\n"

            ex = FleetExecutor(_FakeClient(), chat_fn=_chat)
            miss_res = ex.execute_task(
                instruction="write hello.py",
                workspace_dir=str(ws),
                target_files=["hello.py"],
                preferred_node="n1",
                preferred_model="qwen2.5-coder:14b",
                strict_node=True,
                strict_model=True,
            )
            self.assertEqual(miss_res["status"], "escalate_to_master")
            self.assertIn("strict_model=True", miss_res["reason"])
            self.assertEqual(calls, [])

            # 3. Fast 1-shot format retry recovers missing ===FILE:=== on SAME model
            ok_res = ex.execute_task(
                instruction="write hello.py",
                workspace_dir=str(ws),
                target_files=["hello.py"],
                verify_cmd="python3 hello.py",
                preferred_node="n1",
                preferred_model="qwen3:14b",
                max_retries=0,
                strict_node=True,
                strict_model=True,
            )
            self.assertEqual(ok_res["status"], "passed")
            self.assertEqual(calls, ["qwen3:14b", "qwen3:14b"])
            self.assertTrue((ws / "hello.py").is_file())

        # 4. Real cross-sheet ERC + verify_netlist gate on workflow-esp32p4-c5
        bench_ws = Path(__file__).resolve().parent.parent / "workspaces" / "archive" / "workflow-esp32p4-c5"
        if (bench_ws / "schematics" / "Board.kicad_sch").is_file():
            g = run_pcb_final_acceptance_gate(bench_ws)
            self.assertTrue(g["applicable"])
            self.assertTrue(g["ok"], f"Unexpected gate failure: {g}")

    def test_datasheet_anchored_pcb_compliance_and_plan_checks(self) -> None:
        import importlib.util
        from mcp_server.plan_analyzer import audit_plan_against_capabilities

        repo_root = Path(__file__).resolve().parent.parent
        mod_path = repo_root / "opencode" / "skills" / "pcb-design" / "scripts" / "verify_datasheet_compliance.py"
        spec = importlib.util.spec_from_file_location("verify_datasheet_compliance", mod_path)
        assert spec and spec.loader
        vdc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vdc)

        # 1. Plan analyzer flags MISSING_DATASHEET_CHECKLIST, PDF_TASK_ON_DIRECT_HTTP, SYNTHETIC_SCHEMATIC_EMITTER, PROSE_ONLY_PASSIVES
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            plan = {
                "tasks": [
                    {
                        "id": "refs",
                        "role": "pcb",
                        "instruction": "Extract from local PDF into reference_audit.md",
                        "target_files": ["docs/reference_audit.md"],
                        "context_files": ["reference/datasheets/esp32-p4_datasheet_en.pdf"],
                        "assigned_endpoints": ["deepseek"],
                        "verify_cmd": "grep -qi v3 docs/reference_audit.md",
                    },
                    {
                        "id": "bom",
                        "role": "pcb",
                        "instruction": "Store comma-separated passives in the passives column",
                        "target_files": ["bom/BOM.csv"],
                        "verify_cmd": "python3 -c \"assert True\"",
                    },
                    {
                        "id": "s1",
                        "role": "pcb",
                        "instruction": "Emit synthetic Custom:* box symbols with sequential pins",
                        "target_files": ["scripts/gen_sch_power.py"],
                        "verify_cmd": "python3 scripts/gen_sch_power.py && kicad-cli sch export netlist schematics/Power.kicad_sch",
                    },
                    {
                        "id": "s2",
                        "role": "pcb",
                        "target_files": ["scripts/gen_sch_p4.py"],
                        "verify_cmd": "python3 scripts/gen_sch_p4.py && kicad-cli sch export netlist schematics/P4.kicad_sch",
                    },
                ]
            }
            audit = audit_plan_against_capabilities(
                ws,
                plan,
                manifest={
                    "cli_tools": {"kicad-cli": True},
                    "enabled_domains": {"pcb": True},
                    "endpoints": [{"id": "deepseek", "kind": "direct_http", "can_read_disk": False}],
                },
            )
            codes = {f["code"] for f in audit["findings"]}
            self.assertIn("MISSING_DATASHEET_CHECKLIST", codes)
            self.assertIn("PDF_TASK_ON_DIRECT_HTTP", codes)
            self.assertIn("SYNTHETIC_SCHEMATIC_EMITTER", codes)
            self.assertIn("PROSE_ONLY_PASSIVES", codes)

            # 2. Compliance verifier catches every real gap on workflow-esp32p4-c5/reports/Board.net
            real_net = repo_root / "workspaces" / "archive" / "workflow-esp32p4-c5" / "reports" / "Board.net"
            if real_net.is_file():
                chk = {
                    "datasheets": [{"id": "esp32-p4", "file": "esp32-p4.pdf", "revision": "v0.7", "revision_gap_note": "v0.7 vs v3.0+"}],
                    "reference_baseline": {"name": "OLIMEX ESP32-P4-PC Rev.D", "min_ratio": 0.5, "counts": {"C": 136, "R": 101, "L": 10}},
                    "ics": [{
                        "ref": "U1", "mpn": "ESP32-P4NRW32", "package": "QFN-104", "min_pins": 104,
                        "requires_external_flash": True,
                        "strapping_pins": [{"name": "GPIO34", "default": "floating", "require_pull": True}],
                    }],
                    "connectors": [{"ref": "J3", "kind": "usb-c", "min_pins": 16, "require_cc_pulldowns": True, "require_vbus_divider": True}],
                    "switching_regulators": ["U10", "U11"],
                    "required_bus_pullups": {"i2c_prefixes": ["I2C0_"], "sdmmc_prefixes": ["SDMMC0_CMD"]},
                    "min_passives": {"C": 20, "R": 20, "L": 2},
                }
                (ws / "docs").mkdir(parents=True, exist_ok=True)
                (ws / "docs" / "datasheet_checklist.json").write_text(json.dumps(chk), encoding="utf-8")
                res_bad = vdc.check_compliance(ws, netlist_rel=str(real_net))
                self.assertFalse(res_bad["ok"])
                joined = "\n".join(res_bad["errors"])
                self.assertIn("pin-count mismatch", joined)
                self.assertIn("external NOR flash", joined)
                self.assertIn("CC1", joined)
                self.assertIn("VBUS_DET", joined)
                self.assertIn("inductor", joined)
                self.assertIn("I2C0_SDA", joined)
                self.assertIn("SDMMC0_CMD", joined)
                self.assertIn("C*", joined)
                self.assertTrue(any("OLIMEX" in w for w in res_bad["warnings"]))

            # 3. Compliance verifier PASSES on a compliant XML netlist
            good_xml = """<export version="E">
              <components>
                <comp ref="U1"><value>ESP32-P4NRW32X</value><footprint>QFN-104</footprint></comp>
                <comp ref="U2"><value>W25Q128JVSIQ</value><footprint>SOIC-8</footprint></comp>
                <comp ref="U10"><value>TPS63020</value><footprint>VSON-14</footprint></comp>
                <comp ref="J3"><value>USB4105</value><footprint>USB_C</footprint></comp>
                <comp ref="L1"><value>2.2uH</value><footprint>L_0805</footprint></comp>
                <comp ref="C1"><value>10uF</value><footprint>C_0603</footprint></comp>
                <comp ref="R1"><value>5.1k</value><footprint>R_0402</footprint></comp>
                <comp ref="R2"><value>5.1k</value><footprint>R_0402</footprint></comp>
                <comp ref="R3"><value>10k</value><footprint>R_0402</footprint></comp>
                <comp ref="R4"><value>4.7k</value><footprint>R_0402</footprint></comp>
                <comp ref="R5"><value>4.7k</value><footprint>R_0402</footprint></comp>
              </components>
              <nets>
                <net name="/GND"><node ref="R1" pin="2"/><node ref="R2" pin="2"/><node ref="C1" pin="2"/><node ref="U1" pin="1"/><node ref="J3" pin="1"/></net>
                <net name="/CC1"><node ref="J3" pin="2" pinfunction="CC1"/><node ref="R1" pin="1"/></net>
                <net name="/CC2"><node ref="J3" pin="3" pinfunction="CC2"/><node ref="R2" pin="1"/></net>
                <net name="/SW1"><node ref="U10" pin="1"/><node ref="L1" pin="1"/></net>
                <net name="/GPIO34"><node ref="U1" pin="2" pinfunction="GPIO34"/><node ref="R3" pin="1"/></net>
                <net name="/I2C0_SDA"><node ref="U1" pin="3"/><node ref="R4" pin="1"/></net>
                <net name="/USB_HS_VBUS_DET"><node ref="J3" pin="4"/><node ref="U1" pin="4"/><node ref="R5" pin="1"/></net>
              </nets>
            </export>"""
            (ws / "reports").mkdir(parents=True, exist_ok=True)
            (ws / "reports" / "Board.net").write_text(good_xml, encoding="utf-8")
            good_chk = {
                "datasheets": [{"id": "esp32-p4", "file": "p4.pdf", "revision": "v3.0"}],
                "ics": [{"ref": "U1", "mpn": "ESP32-P4NRW32X", "package": "QFN-104", "min_pins": 4, "requires_external_flash": True, "strapping_pins": [{"name": "GPIO34", "require_pull": True}]}],
                "connectors": [{"ref": "J3", "kind": "usb-c", "min_pins": 4, "require_cc_pulldowns": True, "require_vbus_divider": True}],
                "switching_regulators": ["U10"],
                "required_bus_pullups": {"i2c_prefixes": ["I2C0_"]},
                "min_passives": {"C": 1, "R": 5, "L": 1},
            }
            (ws / "docs" / "datasheet_checklist.json").write_text(json.dumps(good_chk), encoding="utf-8")
            res_ok = vdc.check_compliance(ws)
            self.assertTrue(res_ok["ok"], f"Expected PASS, got: {res_ok['errors']}")

    def test_datasheet_refs_spec_context_spec_gap_and_prompt_sync(self) -> None:
        from mcp_server.plan_analyzer import audit_plan_against_capabilities, negative_test_verify_cmd
        from mcp_server.spec_context import build_task_spec_context, is_spec_gap_error

        repo_root = Path(__file__).resolve().parent.parent

        # 1. Negative-test verify_cmd catches stub-passing checks
        self.assertTrue(negative_test_verify_cmd("test -s bom/BOM.csv", ["bom/BOM.csv"])["weak"])
        self.assertTrue(negative_test_verify_cmd("python3 -m py_compile scripts/sch.py", ["scripts/sch.py"])["weak"])
        self.assertFalse(
            negative_test_verify_cmd(
                "python3 -c \"import csv; assert len(list(csv.DictReader(open('bom/BOM.csv'))))>=5\"",
                ["bom/BOM.csv"],
            )["weak"]
        )

        # 2. Plan analyzer catches UNKNOWN_PYTHON_IMPORT, MISSING_DATASHEET_REFS, MISSING_REFERENCE_FILE
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "bom").mkdir()
            (ws / "bom" / "BOM.csv").write_text("ref,section,MPN\nU1,p4,ESP32-P4NRW32X\n", encoding="utf-8")
            (ws / "scripts").mkdir()
            (ws / "scripts" / "sch.py").write_text("def build_real_sheet(section, components, out_path):\n    pass\n", encoding="utf-8")
            (ws / "docs" / "refs" / "t1").mkdir(parents=True)
            (ws / "docs" / "refs" / "t1" / "p1.txt").write_text("GPIO34 floating strap requires 10k pull-down", encoding="utf-8")

            plan = {
                "tasks": [{
                    "id": "t1",
                    "role": "pcb",
                    "instruction": "Use `from nonexistent_kicad_pkg_xyz import Sheet` to emit schematic",
                    "target_files": ["scripts/gen_sch_p4.py"],
                    "context_files": ["bom/BOM.csv", "scripts/sch.py", "missing_ref.pdf"],
                    "verify_cmd": "python3 scripts/gen_sch_p4.py && kicad-cli sch export netlist schematics/P4.kicad_sch",
                }]
            }
            audit = audit_plan_against_capabilities(
                ws, plan, manifest={"cli_tools": {"kicad-cli": True}, "enabled_domains": {"pcb": True}, "endpoints": []}
            )
            codes = {f["code"] for f in audit["findings"]}
            self.assertIn("UNKNOWN_PYTHON_IMPORT", codes)
            self.assertIn("MISSING_DATASHEET_REFS", codes)
            self.assertIn("MISSING_REFERENCE_FILE", codes)

            # 3. Auto-injected spec context includes exact CSV headers, Python signatures, and endpoint-aware refs
            t_rich = {
                "context_files": ["bom/BOM.csv", "scripts/sch.py"],
                "components_spec": [{"ref": "U11", "mpn": "TPS563202S"}],
                "connections_spec": ["U11.2(SW) -> L1.1"],
                "placement_spec": ["Keep C1 within 2mm of VIN/GND"],
                "datasheet_refs": [{
                    "doc_id": "esp32-p4", "file": "p4.pdf", "page": 36, "figure": "Strapping",
                    "png": "docs/refs/t1/p1.png", "text_file": "docs/refs/t1/p1.txt",
                }],
            }
            ctx_vision = build_task_spec_context(ws, t_rich, include_image_paths=True)
            ctx_text = build_task_spec_context(ws, t_rich, include_image_paths=False)
            self.assertIn("['ref', 'section', 'MPN']", ctx_vision)
            self.assertIn("def build_real_sheet(section, components, out_path)", ctx_vision)
            self.assertIn("[IMAGE]", ctx_vision)
            self.assertIn("docs/refs/t1/p1.png", ctx_vision)
            self.assertIn("[REF]", ctx_text)
            self.assertNotIn("[IMAGE]", ctx_text)
            self.assertIn("GPIO34 floating strap", ctx_text)

        # 4. SPEC_GAP classifier
        self.assertTrue(is_spec_gap_error("KeyError: 'BOM Ref'"))
        self.assertTrue(is_spec_gap_error("ModuleNotFoundError: No module named 'kicad_sch'"))
        self.assertTrue(is_spec_gap_error("IC U1 pin-count mismatch: netlist has 77 pin(s)"))
        self.assertFalse(is_spec_gap_error("AssertionError: expected 42 got 41"))

        # 5. Real extracted datasheet PNGs exist in workflow-esp32p4-c5-real
        real_manifest = repo_root / "workspaces" / "archive" / "workflow-esp32p4-c5-real" / "docs" / "refs" / "p4_mcu" / "manifest.json"
        if real_manifest.is_file():
            mdata = json.loads(real_manifest.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(mdata.get("refs") or []), 3)
            for item in mdata["refs"]:
                png_p = repo_root / "workspaces" / "archive" / "workflow-esp32p4-c5-real" / item["png"]
                self.assertTrue(png_p.is_file() and png_p.stat().st_size > 10000)

        # 6. Single-source-of-truth prompt sync check (repo == ~/.config/opencode/opencode.json['agents'])
        oc_json = Path.home() / ".config" / "opencode" / "opencode.json"
        if oc_json.is_file():
            cfg = json.loads(oc_json.read_text(encoding="utf-8"))
            agents = cfg.get("agents") or {}
            for agent_name, fname in (
                ("fleet-plan", "plan.md"),
                ("fleet-execute", "execute.md"),
                ("fleet-analyze", "analyze.md"),
                ("fleet-assign", "assign.md"),
            ):
                if agent_name in agents:
                    expected = (repo_root / "opencode" / "prompts" / fname).read_text(encoding="utf-8").strip()
                    self.assertEqual(agents[agent_name].get("system"), expected, f"Prompt drift detected for {agent_name}")


class OpencodeTimeoutRecoveryTests(unittest.TestCase):
    def _run_case(self, write_target: bool, verify_cmd: str) -> dict:
        import tempfile
        from unittest import mock
        import mcp_server.server as srv

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            target = ws / "out.py"
            store = mock.MagicMock()
            store.read.return_value = {"selected_models": {"nemotron": "nvidia/nemotron-3-ultra-550b-a55b"}}
            fake_masters = {
                "masters": {
                    "nemotron": {
                        "id": "nemotron",
                        "provider": "nvidia",
                        "model": "nvidia/nemotron-3-ultra-550b-a55b",
                        "base_url": "",
                        "api_key": "",
                    }
                }
            }

            def fake_stream(proc, **kwargs):
                if write_target:
                    target.write_text("print('recovered')\n", encoding="utf-8")
                return [], False, True  # aborted=False, timed_out=True

            fake_proc = mock.MagicMock()
            fake_proc.returncode = -1
            fake_proc.stderr.read.return_value = b""
            task = {
                "id": "t_rec",
                "title": "recovery test",
                "instruction": "write out.py",
                "target_files": ["out.py"],
                "verify_cmd": verify_cmd,
            }
            real_popen = __import__("subprocess").Popen

            def selective_popen(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/true":
                    return fake_proc
                return real_popen(cmd, *args, **kwargs)

            with (
                mock.patch.object(srv, "load_masters_config", return_value=fake_masters),
                mock.patch.object(srv, "_find_opencode_bin", return_value="/usr/bin/true"),
                mock.patch("subprocess.Popen", side_effect=selective_popen),
                mock.patch("mcp_server.verify_report.stream_subprocess_lines", side_effect=fake_stream),
            ):
                return srv._dispatch_openai_peer(task, "nemotron", str(ws), store=store)

    def test_timeout_without_target_files_errors(self):
        res = self._run_case(write_target=False, verify_cmd="python3 out.py")
        self.assertEqual(res.get("status"), "error")
        self.assertIn("timed out", str(res.get("error") or ""))

    def test_timeout_after_target_written_runs_verify_cmd(self):
        res = self._run_case(write_target=True, verify_cmd="python3 out.py")
        self.assertEqual(res.get("status"), "passed", res)

    def test_timeout_after_bad_target_fails_verify_cmd_honestly(self):
        res = self._run_case(write_target=True, verify_cmd="python3 -c 'import sys; sys.exit(7)'")
        self.assertNotEqual(res.get("status"), "passed")
        self.assertNotIn("timed out", str(res.get("error") or ""))


if __name__ == "__main__":
    unittest.main()
