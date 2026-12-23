import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from local_fleet_mcp.fleet_config import LocalWorker
from local_fleet_mcp.fleet_engine import (
    LocalFleetEngine,
    extract_files_from_response,
)
from local_fleet_mcp.server import MCPServer, TOOLS


def _mock_workers() -> dict[str, LocalWorker]:
    return {
        "gpt-oss": LocalWorker("gpt-oss", "ollama", "gpt-oss:20b", "asus", "http://127.0.0.1:11434/v1", ("debug", "implementation"), 43.0),
        "gemma": LocalWorker("gemma", "ollama", "gemma4:12b", "asus", "http://127.0.0.1:11434/v1", ("scout", "test", "docs"), 40.0),
        "i7": LocalWorker("i7", "lenovo-i7-colibri", "qwen36-35b", "i7", "http://10.206.180.162:8000/v1", ("implementation", "algorithm"), 32.0),
        "gpu2": LocalWorker("gpu2", "lenovo-gpu-2-colibri", "qwen36-35b", "gpu2", "http://10.206.180.58:8000/v1", ("implementation", "algorithm"), 32.0),
        "i9": LocalWorker("i9", "lenovo-i9-colibri", "qwen36-35b", "i9", "http://10.206.180.49:8000/v1", ("test", "docs"), 11.5),
    }


class LocalFleetMCPTests(unittest.TestCase):
    def test_extract_files_and_reject_traversal(self):
        resp = (
            "===FILE: pkg/a.py===\n"
            "def add(a, b):\n    return a + b\n"
            "===END_FILE===\n"
            "===FILE: ../escape.py===\n"
            "bad\n"
            "===END_FILE===\n"
        )
        files = extract_files_from_response(resp, ["pkg/a.py"])
        self.assertEqual(list(files.keys()), ["pkg/a.py"])
        self.assertIn("return a + b", files["pkg/a.py"])

        # Single-file fenced fallback
        fenced = "Here is the code:\n```python\nX = 42\n```\n"
        files2 = extract_files_from_response(fenced, ["mod.py"])
        self.assertEqual(files2, {"mod.py": "X = 42\n"})

    def test_parallel_dispatch_across_four_slots(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as stg:
            active_slots = set()
            peak_parallel = 0
            lock = threading.Lock()

            def fake_chat(worker: LocalWorker, messages, max_tokens, timeout):
                nonlocal peak_parallel
                with lock:
                    active_slots.add(worker.slot)
                    peak_parallel = max(peak_parallel, len(active_slots))
                time.sleep(0.18)
                with lock:
                    active_slots.discard(worker.slot)
                # Extract target filename from prompt
                prompt = messages[-1]["content"]
                fname = prompt.split("TARGET FILES TO WRITE: ")[1].splitlines()[0].strip()
                return {
                    "text": f"===FILE: {fname}===\nVAL = '{worker.slot}'\n===END_FILE===\n",
                    "elapsed_s": 0.18,
                    "ttft_s": 0.05,
                    "tokens": 20,
                    "tok_s": 40.0,
                }

            engine = LocalFleetEngine(staging_root=Path(stg), chat_fn=fake_chat)
            ready = _mock_workers()
            with patch.object(engine, "_ready_workers", return_value=(ready, {})):
                tasks = [
                    {"task_id": f"t{i}", "instruction": f"Write m{i}.py", "target_files": [f"m{i}.py"], "verify_cmd": f"python3 -c 'import m{i}; assert m{i}.VAL'"}
                    for i in range(4)
                ]
                res = engine.dispatch_parallel(tasks, ws, auto_apply=True)

            self.assertEqual(res["status"], "all_passed")
            self.assertEqual(res["passed"], 4)
            self.assertGreaterEqual(peak_parallel, 3)
            self.assertEqual(len(res["parallel_slots_used"]), 4)
            for i in range(4):
                self.assertTrue((Path(ws) / f"m{i}.py").is_file())

    def test_local_verify_retry_switches_worker_and_passes(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as stg:
            calls = []

            def fake_chat(worker: LocalWorker, messages, max_tokens, timeout):
                calls.append(worker.key)
                if len(calls) == 1:
                    # First attempt has a bug
                    code = "def double(x):\n    return x + 1\n"
                else:
                    # Second attempt (after traceback feedback) fixes it
                    self.assertIn("AssertionError", messages[-1]["content"])
                    code = "def double(x):\n    return x * 2\n"
                return {
                    "text": f"===FILE: calc.py===\n{code}===END_FILE===\n",
                    "elapsed_s": 0.1,
                    "ttft_s": 0.02,
                    "tokens": 18,
                    "tok_s": 35.0,
                }

            engine = LocalFleetEngine(staging_root=Path(stg), chat_fn=fake_chat)
            ready = _mock_workers()
            with patch.object(engine, "_ready_workers", return_value=(ready, {})):
                res = engine.run_task(
                    instruction="Implement double(x)",
                    workspace_dir=ws,
                    target_files=["calc.py"],
                    verify_cmd="python3 -c 'import calc; assert calc.double(5) == 10'",
                    max_local_retries=2,
                    auto_apply=False,
                )

            self.assertEqual(res["status"], "passed")
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(calls[0], calls[1])  # Switched to a different local worker!
            self.assertFalse((Path(ws) / "calc.py").exists())  # Staged, not applied yet

            # Now apply staged result via fleet_apply_result
            applied = engine.apply_result(res["run_id"], res["task_id"], ws)
            self.assertTrue(applied["applied"])
            self.assertIn("return x * 2", (Path(ws) / "calc.py").read_text())

    def test_race_solve_picks_passing_candidate(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as stg:
            def fake_chat(worker: LocalWorker, messages, max_tokens, timeout):
                # Only i7 produces the right answer; other racers fail verification
                val = "42" if worker.slot == "i7" else "0"
                return {
                    "text": f"===FILE: answer.py===\nANSWER = {val}\n===END_FILE===\n",
                    "elapsed_s": 0.08,
                    "ttft_s": 0.02,
                    "tokens": 10,
                    "tok_s": 30.0,
                }

            engine = LocalFleetEngine(staging_root=Path(stg), chat_fn=fake_chat)
            ready = _mock_workers()
            with patch.object(engine, "_ready_workers", return_value=(ready, {})):
                res = engine.race_solve(
                    instruction="Set ANSWER = 42",
                    workspace_dir=ws,
                    target_files=["answer.py"],
                    verify_cmd="python3 -c 'import answer; assert answer.ANSWER == 42'",
                    auto_apply=True,
                    max_racers=3,
                )

            self.assertEqual(res["status"], "passed")
            self.assertEqual(res["winner_slot"], "i7")
            self.assertTrue(res["applied"])
            self.assertIn("42", (Path(ws) / "answer.py").read_text())

    def test_work_stealing_keeps_all_four_slots_busy(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as stg:
            def asymmetric_chat(worker: LocalWorker, messages, max_tokens, timeout):
                # Simulate i9 (CPU) being 4x slower than i7/gpu2/asus
                delay = 0.24 if worker.slot == "i9" else 0.05
                time.sleep(delay)
                prompt = messages[-1]["content"]
                fname = prompt.split("TARGET FILES TO WRITE: ")[1].splitlines()[0].strip()
                return {
                    "text": f"===FILE: {fname}===\nSLOT = '{worker.slot}'\n===END_FILE===\n",
                    "elapsed_s": delay,
                    "ttft_s": 0.01,
                    "tokens": 12,
                    "tok_s": 30.0,
                }

            engine = LocalFleetEngine(staging_root=Path(stg), chat_fn=asymmetric_chat)
            ready = _mock_workers()
            with patch.object(engine, "_ready_workers", return_value=(ready, {})):
                tasks = [
                    {"task_id": f"w{i}", "instruction": f"Write f{i}.py", "target_files": [f"f{i}.py"]}
                    for i in range(10)
                ]
                res = engine.dispatch_parallel(tasks, ws, auto_apply=True)

            self.assertEqual(res["status"], "all_passed")
            self.assertEqual(res["passed"], 10)
            per_slot = res["tasks_per_slot"]
            # Every single laptop (including all 3 Lenovos) did work, and fast laptops stole more than slow i9
            for slot in ("i7", "gpu2", "i9", "asus"):
                self.assertGreaterEqual(per_slot[slot], 1)
            self.assertGreater(per_slot["i7"] + per_slot["gpu2"], per_slot["i9"] * 2)

    def test_disabled_slot_excluded_from_fleet_status_and_routing(self):
        with tempfile.TemporaryDirectory() as td:
            routing = Path(td) / "fleet-routing.json"
            routing.write_text(json.dumps({"enabled_slots": {"asus": True, "i7": True, "i9": False, "gpu2": True}}))
            engine = LocalFleetEngine(routing_path=routing)
            mock_w = _mock_workers()
            fake_health = {
                "asus": {"slot": "asus", "ready": True, "models_available": ["gpt-oss:20b", "gemma4:12b"]},
                "i7": {"slot": "i7", "ready": True, "models_available": ["qwen36-35b"]},
                "i9": {"slot": "i9", "ready": True, "models_available": ["qwen36-35b"]},
                "gpu2": {"slot": "gpu2", "ready": True, "models_available": ["qwen36-35b"]},
            }
            with patch("local_fleet_mcp.fleet_engine.load_workers", return_value=mock_w), \
                 patch("local_fleet_mcp.fleet_engine.probe_fleet", return_value=fake_health):
                st = engine.fleet_status()
                self.assertEqual(st["online_slots"], 3)
                self.assertEqual(st["disabled_slots"], ["i9"])
                self.assertNotIn("i9", [w["slot"] for w in st["ready_workers"]])
                ready, _ = engine._ready_workers()
                self.assertNotIn("i9", ready)
                self.assertIn("i7", ready)
                self.assertIn("gpu2", ready)

    def test_prompt_alias_and_absolute_paths_inside_workspace(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as stg:
            src = Path(ws) / "ESP_configure_AP-mode.py"
            src.write_text("print('esp')\n")
            out_abs = str(Path(ws) / "docs" / "esp.md")

            def fake_chat(worker: LocalWorker, messages, max_tokens, timeout):
                return {
                    "text": "===FILE: docs/esp.md===\n# ESP Doc\n===END_FILE===\n",
                    "elapsed_s": 0.05,
                    "ttft_s": 0.01,
                    "tokens": 10,
                    "tok_s": 30.0,
                }

            engine = LocalFleetEngine(staging_root=Path(stg), chat_fn=fake_chat)
            with patch.object(engine, "_ready_workers", return_value=(_mock_workers(), {})):
                # Uses alias 'prompt' instead of 'instruction' AND absolute paths inside workspace!
                res = engine.dispatch_parallel(
                    [{"task_id": "esp1", "prompt": "Document ESP script", "target_files": [out_abs], "context_files": [str(src)]}],
                    ws,
                    auto_apply=True,
                )
            self.assertEqual(res["status"], "all_passed")
            self.assertTrue((Path(ws) / "docs" / "esp.md").is_file())

            # Absolute path OUTSIDE workspace is still rejected
            bad = engine.dispatch_parallel(
                [{"task_id": "bad", "prompt": "x", "target_files": ["/etc/passwd"]}],
                ws,
            )
            self.assertEqual(bad["status"], "error")

    def test_conflicting_parallel_target_files_rejected(self):
        engine = LocalFleetEngine()
        res = engine.dispatch_parallel(
            [
                {"task_id": "a", "instruction": "x", "target_files": ["shared1.py", "shared2.py"]},
                {"task_id": "b", "instruction": "y", "target_files": ["shared1.py", "shared2.py"]},
            ],
            ".",
        )
        self.assertEqual(res["status"], "error")
        self.assertIn("Conflicting target_files", res["error"])
        # All conflicts reported at once so the cloud model never wastes multiple turns
        self.assertIn("shared1.py", res["error"])
        self.assertIn("shared2.py", res["error"])
        self.assertIn("context_files", res["error"])

    def test_read_only_parallel_scout_allows_overlapping_context_files(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as stg:
            (Path(ws) / "app.py").write_text("def main():\n    return 1\n")
            (Path(ws) / "cfg.py").write_text("PORT = 8080\n")

            def fake_chat(worker: LocalWorker, messages, max_tokens, timeout):
                return {
                    "text": f"Analyzed by {worker.slot}: looks good.",
                    "elapsed_s": 0.05,
                    "ttft_s": 0.01,
                    "tokens": 12,
                    "tok_s": 35.0,
                }

            engine = LocalFleetEngine(staging_root=Path(stg), chat_fn=fake_chat)
            with patch.object(engine, "_ready_workers", return_value=(_mock_workers(), {})):
                res = engine.dispatch_parallel(
                    [
                        {"task_id": "p1", "instruction": "Analyze architecture", "context_files": ["app.py", "cfg.py"], "task_type": "scout"},
                        {"task_id": "p2", "instruction": "Analyze error handling", "context_files": ["app.py", "cfg.py"], "task_type": "scout"},
                    ],
                    ws,
                )
            self.assertEqual(res["status"], "all_passed")
            self.assertEqual(res["passed"], 2)
            self.assertTrue(all("Analyzed by" in r.get("summary", "") for r in res["results"]))

    def test_stdio_mcp_server_protocol_handshake(self):
        server_path = Path(__file__).resolve().parent.parent / "local_fleet_mcp" / "server.py"
        proc = subprocess.Popen(
            [sys.executable, str(server_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            msgs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            ]
            for m in msgs:
                proc.stdin.write(json.dumps(m) + "\n")
            proc.stdin.flush()
            proc.stdin.close()

            lines = [json.loads(l) for l in proc.stdout.read().splitlines() if l.strip()]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "local-fleet")
            tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
            self.assertEqual(len(tool_names), len(TOOLS))
            self.assertIn("fleet_dispatch_parallel", tool_names)
            self.assertIn("fleet_race_solve", tool_names)
            self.assertEqual(lines[2]["result"], {})
        finally:
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
