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
from mcp_server.executor import FleetExecutor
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
            py = f'"{sys.executable}"'
            res = ex.execute_task(
                instruction="Implement add(a, b)",
                workspace_dir=ws,
                target_files=["calc.py"],
                verify_cmd=f'{py} -c "import calc; assert calc.add(2, 3) == 5"',
                max_retries=2,
            )
            self.assertEqual(res["status"], "passed")
            self.assertEqual(used_models[0], ("lenovo-i7", "qwen2.5-coder:14b"))
            self.assertEqual(used_models[1], ("lenovo-i7", "gpt-oss:20b"))
            self.assertTrue((Path(ws) / "calc.py").is_file())
            self.assertNotIn(("lenovo-i9", "claim"), fc.actions)

            # Path outside workspace rejected
            outside_path = str(Path(ws).parent / "outside_secret.txt")
            bad = ex.execute_task("x", ws, [outside_path])
            self.assertEqual(bad["status"], "error")

            # Always-failing verification escalates to Master
            ex_fail = FleetExecutor(fc, chat_fn=lambda n, m, msgs, t: "===FILE: bad.py===\nX=0\n===END_FILE===\n")
            esc = ex_fail.execute_task("x", ws, ["bad.py"], verify_cmd=f'{py} -c "import bad; assert bad.X==1"', max_retries=1)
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
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
