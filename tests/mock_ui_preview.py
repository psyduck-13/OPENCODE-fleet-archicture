#!/usr/bin/env python3
"""Interactive MOCK UI preview for OpenCode Fleet v2 — launches both:
  1. OrchestratorWidget (ASUS controller view)
  2. NodeWidget (Lenovo_P14-i9 worker node view)

Side-by-side on your desktop with realistic mock data for all 7 ZeroTier devices.
Zero systemd services, zero real configs modified, zero network calls required.

Usage:
  .venv-fleet/bin/python tests/mock_ui_preview.py
"""
from __future__ import annotations

from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6 import QtCore as C, QtWidgets as W
from node.node_widget import NodeWidget
from orchestrator.orchestrator_widget import OrchestratorWidget

MOCK_MODELS = [
    "qwen2.5-coder:14b",
    "qwen3:14b",
    "gpt-oss:20b",
    "gemma4:12b",
    "devstral-small-2:24b",
]


def _build_mock_state():
    return {
        "active_master": "deepseek",
        "active_mode": "execute",
        "nodes": [
            {
                "id": "lenovo-i9",
                "name": "Lenovo_P14-i9",
                "ip": "10.206.180.49",
                "online": True,
                "agent_online": True,
                "enabled_by_user": True,
                "orchestrator_control_enabled": True,
                "ollama_status": "active",
                "current_user": "ASUS-TUF",
                "current_user_ip": "10.206.180.21",
                "current_task": "task-1 (parser)",
                "installed_models": MOCK_MODELS,
                "loaded_models": ["qwen2.5-coder:14b"],
                "metrics": {
                    "cpu_percent": 62.4,
                    "temp_c": 74.0,
                    "ram": {"used_gb": 19.8, "total_gb": 32.0, "percent": 61.9},
                    "gpu": {"available": True, "util_percent": 84.0, "vram_used_gb": 9.4, "vram_total_gb": 12.0, "vram_percent": 78.3, "temp_c": 74.0},
                    "ollama_proc": {"cpu_percent": 185.0, "ram_gb": 10.6, "running": True},
                },
            },
            {
                "id": "lenovo-i7",
                "name": "Lenovo_P14-i7",
                "ip": "10.206.180.162",
                "online": True,
                "agent_online": True,
                "enabled_by_user": True,
                "orchestrator_control_enabled": True,
                "ollama_status": "active",
                "current_user": "",
                "current_task": "",
                "installed_models": MOCK_MODELS,
                "loaded_models": ["qwen3:14b"],
                "metrics": {
                    "cpu_percent": 14.2,
                    "ram": {"used_gb": 13.1, "total_gb": 32.0, "percent": 40.9},
                    "gpu": {"available": True, "util_percent": 6.0, "vram_used_gb": 5.8, "vram_total_gb": 8.0, "vram_percent": 72.5},
                    "ollama_proc": {"cpu_percent": 1.2, "ram_gb": 6.4, "running": True},
                },
            },
            {
                "id": "asus-tuf",
                "name": "ASUS-TUF",
                "ip": "10.206.180.21",
                "online": True,
                "agent_online": True,
                "enabled_by_user": True,
                "orchestrator_control_enabled": True,
                "ollama_status": "active",
                "current_user": "orchestrator",
                "current_task": "verify tests",
                "installed_models": MOCK_MODELS,
                "loaded_models": ["gpt-oss:20b"],
                "metrics": {
                    "cpu_percent": 31.8,
                    "ram": {"used_gb": 14.6, "total_gb": 24.0, "percent": 60.8},
                    "gpu": {"available": True, "util_percent": 45.0, "vram_used_gb": 11.2, "vram_total_gb": 16.0, "vram_percent": 70.0},
                    "ollama_proc": {"cpu_percent": 42.0, "ram_gb": 7.1, "running": True},
                },
            },
            {
                "id": "soham-p14",
                "name": "Soham-LenovoP14",
                "ip": "10.206.180.58",
                "online": True,
                "agent_online": True,
                "enabled_by_user": True,
                "orchestrator_control_enabled": False,  # Locked by node owner!
                "ollama_status": "active",
                "current_user": "Soham (terminal)",
                "current_task": "",
                "installed_models": ["qwen2.5-coder:14b", "gemma4:12b"],
                "loaded_models": ["gemma4:12b"],
                "metrics": {
                    "cpu_percent": 48.0,
                    "ram": {"used_gb": 16.2, "total_gb": 32.0, "percent": 50.6},
                    "gpu": {"available": True, "util_percent": 71.0, "vram_used_gb": 6.1, "vram_total_gb": 8.0, "vram_percent": 76.2},
                    "ollama_proc": {"cpu_percent": 92.0, "ram_gb": 6.8, "running": True},
                },
            },
            {
                "id": "abdullah-p14s",
                "name": "Abdullah-LenovoP14s",
                "ip": "10.206.180.65",
                "online": True,
                "agent_online": True,
                "enabled_by_user": False,  # Excluded in orchestrator widget
                "orchestrator_control_enabled": True,
                "ollama_status": "inactive",
                "current_user": "",
                "current_task": "",
                "installed_models": ["qwen2.5-coder:14b", "qwen3:14b"],
                "loaded_models": [],
                "metrics": {
                    "cpu_percent": 5.1,
                    "ram": {"used_gb": 4.8, "total_gb": 32.0, "percent": 15.0},
                    "gpu": {"available": False, "util_percent": 0.0, "vram_used_gb": 0.0, "vram_total_gb": 0.0, "vram_percent": 0.0},
                    "ollama_proc": {"cpu_percent": 0.0, "ram_gb": 0.0, "running": False},
                },
            },
        ],
    }


def _master_info(mid: str) -> dict:
    catalog = {
        "deepseek": {"id": "deepseek", "label": "DeepSeek DGX (1M)", "live_usage": {"active": True, "rate": 64.2, "total_requests": 28, "total_tokens": 1842300}},
        "nemotron": {"id": "nemotron", "label": "NVIDIA Nemotron", "live_usage": {"active": True, "rate": 49.5, "total_requests": 111, "total_tokens": 44549687}},
        "openai": {"id": "openai", "label": "OpenAI GPT-6.2", "live_usage": {"active": False, "rate": 72.1, "total_requests": 9, "total_tokens": 142800}},
    }
    return catalog[mid]


class MockStore:
    def __init__(self, data: dict):
        self._data = data
    def set_master(self, mid: str):
        self._data["active_master"] = mid
    def set_node_enabled(self, nid: str, enabled: bool):
        for n in self._data["nodes"]:
            if n["id"] == nid:
                n["enabled_by_user"] = enabled
    def read(self):
        return {"active_master": self._data["active_master"], "active_mode": self._data["active_mode"]}


class MockClient:
    def __init__(self, data: dict):
        self._data = data
        self.store = MockStore(data)
    def get_active_master(self):
        return _master_info(self._data["active_master"])
    def get_all_masters(self):
        return [_master_info(k) for k in ("deepseek", "nemotron", "openai")]
    def probe_master(self, master_id: str):
        rtts = {"deepseek": 28.4, "nemotron": 112.6, "openai": 184.2}
        return {"ok": True, "rtt_ms": rtts.get(master_id, 50.0), "message": f"OK (HTTP 200 · {rtts.get(master_id, 50.0)} ms)"}
    def get_all_nodes(self):
        return list(self._data["nodes"])
    def node_action(self, nid: str, action: str, model: str | None = None, **_):
        for n in self._data["nodes"]:
            if n["id"] == nid:
                if not n.get("orchestrator_control_enabled"):
                    return {"ok": False, "error": "Locked by node owner (HTTP 403)"}
                if action == "start":
                    n["ollama_status"] = "active"
                    return {"ok": True, "message": "Started ollama.service"}
                if action == "stop":
                    n["ollama_status"] = "inactive"
                    n["loaded_models"] = []
                    n["current_user"] = ""
                    return {"ok": True, "message": "Stopped ollama.service"}
                if action == "switch_model" and model:
                    n["loaded_models"] = [model]
                    return {"ok": True, "message": f"Loaded {model}"}
                if action == "unload_model":
                    n["loaded_models"] = []
                    return {"ok": True, "message": f"Unloaded {model or 'models'}"}
        return {"ok": False, "error": "Node not found"}


class MockOrchestratorWidget(OrchestratorWidget):
    def __init__(self, data: dict):
        self._mock_data = data
        super().__init__(client=MockClient(data))
        self.setWindowTitle("MOCK — Fleet v2 Orchestrator Widget")

    def poll_async(self) -> None:
        mid = self._mock_data["active_master"]
        self._snapshot_ready.emit({
            "state": {"active_master": mid, "active_mode": self._mock_data["active_mode"]},
            "master": _master_info(mid),
            "all_masters": [_master_info(k) for k in ("deepseek", "nemotron", "openai")],
            "nodes": self._mock_data["nodes"],
            "codex": {"5h_used": 1, "5h_avail": 99, "week_used": 0, "week_avail": 100},
            "plan": {
                "title": "ESP32 Air Unit Docs",
                "checklist": [
                    {"id": "c1", "status": "passed"},
                    {"id": "c2", "status": "passed"},
                    {"id": "c3", "status": "pending"},
                ],
            },
        })


class MockNodeWidget(NodeWidget):
    def __init__(self, data: dict, node_id: str = "lenovo-i9"):
        self._mock_data = data
        self._node_id = node_id
        super().__init__(agent_url="http://127.0.0.1:0")
        self.setWindowTitle(f"MOCK — Node Widget ({node_id})")

    def _this_node(self) -> dict:
        return next(n for n in self._mock_data["nodes"] if n["id"] == self._node_id)

    def _on_orch_toggle_btn(self) -> None:
        enabled = self.orch_btn.isChecked()
        n = self._this_node()
        n["orchestrator_control_enabled"] = enabled
        self._orch_enabled = enabled
        self._style_orch_btn(enabled)
        if not enabled:
            n["current_user"] = ""
        self.term_btn.setEnabled(not enabled)
        self._set_pending("#22C55E" if enabled else "#F59E0B")
        self._show_feedback(
            "Orchestrator engaged" if enabled else "Orchestrator disabled — terminal unlocked",
            True,
        )
        self.poll_async()

    def _on_load_model(self) -> None:
        n = self._this_node()
        model = self.model_combo.currentText().strip() or MOCK_MODELS[0]
        n["loaded_models"] = [model]
        self._show_feedback(f"[MOCK] Loaded {model}", True)
        self.poll_async()

    def _on_unload_model(self) -> None:
        n = self._this_node()
        model = self.model_combo.currentText().strip()
        n["loaded_models"] = []
        self._show_feedback(f"[MOCK] Unloaded {model or 'models'}", True)
        self.poll_async()

    def _on_start_service(self) -> None:
        n = self._this_node()
        n["ollama_status"] = "active"
        self._show_feedback("[MOCK] Started ollama.service", True)
        self.poll_async()

    def _on_stop_service(self) -> None:
        n = self._this_node()
        n["ollama_status"] = "inactive"
        n["loaded_models"] = []
        n["current_user"] = ""
        self._show_feedback("[MOCK] Stopped ollama.service", True)
        self.poll_async()

    def poll_async(self) -> None:
        n = self._this_node()
        peers = [
            {
                "id": p["id"],
                "name": p["name"],
                "ip": p["ip"],
                "online": p["online"],
                "current_user": p["current_user"],
                "loaded_model": (p["loaded_models"] or [""])[0],
                "ollama_status": p["ollama_status"],
            }
            for p in self._mock_data["nodes"]
        ]
        self._snapshot_ready.emit({
            "online": True,
            "node_id": n["id"],
            "node_name": f"{n['name']} (MOCK)",
            "orchestrator_control_enabled": n["orchestrator_control_enabled"],
            "active_claim": {"user": n["current_user"], "ip": n.get("current_user_ip", ""), "task": n["current_task"]} if n["current_user"] else None,
            "ollama": {
                "service_state": n["ollama_status"],
                "installed_models": n["installed_models"],
                "loaded_models": n["loaded_models"],
            },
            "metrics": n["metrics"],
        })


def main() -> int:
    app = W.QApplication(sys.argv)
    shared = _build_mock_state()

    orch = MockOrchestratorWidget(shared)
    node = MockNodeWidget(shared, "lenovo-i9")

    # Sync node changes visually into orchestrator widget every 1s
    sync_timer = C.QTimer()
    sync_timer.setInterval(1000)
    sync_timer.timeout.connect(lambda: (orch.poll_async(), node.poll_async()))
    sync_timer.start()

    orch.move(80, 60)
    node.move(525, 60)
    orch.show()
    node.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
