import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6 import QtWidgets as W

from control_center.app import DEFAULTS
from control_center.status_app import StatusController
from control_center.status_widget import FeedbackButton


class StatusWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = W.QApplication.instance() or W.QApplication([])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.controller = StatusController(
            self.app, dict(DEFAULTS), Path(self.folder.name), offline=True
        )
        self.win = self.controller.window
        self.app.processEvents()

    def tearDown(self):
        self.controller.timer.stop()
        self.win._save_timer.stop()
        self.controller.tray.hide()
        self.controller.backend.close()
        self.win.hide()
        self.win.deleteLater()
        self.app.processEvents()
        self.folder.cleanup()

    def test_all_six_llm_cards_present(self):
        self.assertEqual(
            list(self.win.cards.keys()),
            ["openai", "nvidia", "asus", "i7", "i9", "gpu2"],
        )

    def test_openai_limits_availability_and_activity_bar(self):
        self.controller.state.update(
            "openai",
            available=True,
            connected=True,
            connectivity="connected (HTTP 200)",
            latency_ms=112.4,
            active_account="OpenAI 2",
            active_account_email="user2@example.com",
            registered_accounts=["OpenAI 2", "OpenAI"],
            auth="OpenAI 2 (user2@example.com)",
            provider_state="active",
            designation="Standby",
            usage={
                "5h": (82, time.time() + 7200),
                "5h_used": 18,
                "week": (64, time.time() + 172800),
                "week_used": 36,
                "credits": "unlimited",
            },
            active=False,
        )
        self.controller.refresh()
        card = self.win.cards["openai"]
        self.assertIn("OpenAI 2 (user2@example.com)", card.subtitle_lbl.text())
        self.assertIn("5h 18% used / 82% avail", card.subtitle_lbl.text())
        self.assertIn("Wk 36% used / 64% avail", card.subtitle_lbl.text())
        self.assertIn("Used: 18% · Available: 82%", card.limit_5h_lbl.text())
        self.assertIn("Used: 36% · Available: 64%", card.limit_wk_lbl.text())
        self.assertIn("OpenAI 2 (user2@example.com)", card.account_lbl.text())
        self.assertEqual(card.activity_bar.mode, "idle")

        # Simulate active OpenAI inference -> bar switches to active mode
        self.controller.state.event("openai", {"type": "request_start", "request": "oa-1"})
        self.controller.refresh()
        self.assertEqual(card.activity_bar.mode, "active")

    def test_nemotron_connectivity_latency_and_rate(self):
        self.controller.state.update(
            "nvidia",
            available=True,
            connected=True,
            connectivity="reachable (OpenCode auth · HTTP 401)",
            latency_ms=85.5,
            rate=54.2,
            active=True,
            provider_state="active",
            designation="Active Supervisor",
            total_requests=7,
            total_tokens=4200,
        )
        self.controller.refresh()
        card = self.win.cards["nvidia"]
        self.assertIn("86 ms", card.subtitle_lbl.text())
        self.assertIn("54.2 tok/s", card.activity_lbl.text())
        self.assertIn("54.2 tok/s", card.perf_lbl.text())
        self.assertIn("Requests: 7", card.counts_lbl.text())
        self.assertEqual(card.activity_bar.mode, "active")

    def test_local_cards_ip_activity_and_button_states(self):
        self.controller.state.update(
            "i7",
            connected=True,
            inference_ready=True,
            management=True,
            managed_service=True,
            active=True,
            rate=32.5,
            context=2048,
            capacity=16384,
            cpu=45.0,
            gpu=88.0,
            vram_used_gb=6.4,
            vram_total_gb=8.0,
            host_port="10.206.180.162:8000",
            model="qwen36-35b",
            backend="Vulkan (configured)",
        )
        self.controller.refresh()
        i7 = self.win.cards["i7"]
        self.assertIn("10.206.180.162:8000", i7.subtitle_lbl.text())
        self.assertIn("32.5 tok/s", i7.perf_lbl.text())
        self.assertIn("6.40/8.00 GB", i7.hw_lbl.text())
        self.assertEqual(i7.activity_bar.mode, "active")
        # Stop remains clickable while running (prompts confirmation before force-stopping)
        self.assertTrue(i7.stop_btn.isEnabled())

        # Loading state animates loading bar
        self.controller.state.update("i9", pending="Service starting", active=False, connected=False)
        self.controller.refresh()
        self.assertEqual(self.win.cards["i9"].activity_bar.mode, "loading")

    def test_feedback_button_visual_lifecycle(self):
        btn = FeedbackButton("Start", "Start service", variant="start")
        self.assertEqual(btn.visual_state, "idle")
        btn.begin_pending("Starting…")
        self.assertEqual(btn.visual_state, "pending")
        self.assertFalse(btn.isEnabled())
        btn.complete_from_thread(True, "Service ready")
        self.app.processEvents()
        self.assertEqual(btn.visual_state, "success")
        self.assertIn("✓", btn.text())

        btn.begin_pending("Stopping…")
        btn.complete_from_thread(False, "SSH refused")
        self.app.processEvents()
        self.assertEqual(btn.visual_state, "error")
        self.assertIn("✗", btn.text())

    def test_start_stop_wired_to_backend(self):
        self.controller.state.update(
            "asus",
            connected=True,
            management=True,
            managed_service=True,
            active=False,
            installed=["gpt-oss:20b", "gemma4:12b"],
        )
        self.controller.state.update(
            "i7",
            connected=False,
            management=True,
            managed_service=True,
            active=False,
        )
        self.controller.refresh()

        with patch.object(self.controller.backend, "submit", return_value=True) as submit:
            self.win.cards["asus"].start_btn.click()
            self.assertEqual(submit.call_args[0][0], "asus")
            self.assertEqual(submit.call_args[0][1], "start_load")
            self.assertEqual(submit.call_args[0][2], "gpt-oss:20b")

            self.win.cards["i7"].start_btn.click()
            self.assertEqual(submit.call_args[0][0], "i7")
            self.assertEqual(submit.call_args[0][1], "start")

            self.win.cards["asus"].stop_btn.click()
            self.assertEqual(submit.call_args[0][0], "asus")
            self.assertEqual(submit.call_args[0][1], "stop")

    def test_nvidia_poll_does_not_call_codex_usage(self):
        backend = self.controller.backend
        backend.last["nvidia_auth"] = -1000
        fake_accounts = {
            "nvidia": {
                "active": {"label": "Nvidia", "method": "key", "active": True, "email": None},
                "accounts": [{"label": "Nvidia", "method": "key", "active": True, "email": None}],
            }
        }
        with patch("control_center.backend.opencode_active_accounts", return_value=fake_accounts), \
             patch("control_center.backend.codex_usage") as codex_mock, \
             patch.object(backend, "_probe_cloud_connectivity", return_value=(True, "connected (HTTP 200)", 42.0, 200)):
            backend.poll("nvidia")
            codex_mock.assert_not_called()
            ep = self.controller.state.snapshot()["endpoints"]["nvidia"]
            self.assertTrue(ep["available"])
            self.assertEqual(ep["auth"], "Nvidia (API key stored)")
            self.assertEqual(ep["latency_ms"], 42.0)

    def test_non_resizable_with_collapse_and_pin(self):
        # Resize grip removed and window locked to fixed dimensions
        self.assertFalse(self.win.findChildren(W.QSizeGrip))
        self.assertEqual(self.win.minimumSize(), self.win.maximumSize())

        h = self.win.height()
        self.win.toggle_collapse()
        self.app.processEvents()
        self.assertTrue(self.win.collapsed)
        self.assertLessEqual(self.win.height(), 46)
        self.assertEqual(self.win.minimumSize(), self.win.maximumSize())

        self.win.toggle_collapse()
        self.app.processEvents()
        self.assertFalse(self.win.collapsed)
        self.assertEqual(self.win.height(), h)

        self.win.toggle_pin()
        self.assertTrue(self.win.pinned)

    def test_auto_fit_height_expands_on_card_open(self):
        base_h = self.win.height()
        # Tight fit by default (well below old 740px fixed height)
        self.assertLess(base_h, 680)
        self.win.cards["openai"].toggle_details()
        self.app.processEvents()
        expanded_h = self.win.height()
        self.assertGreater(expanded_h, base_h + 60)
        # Collapsing the card shrinks back tightly
        self.win.cards["openai"].toggle_details()
        self.app.processEvents()
        self.assertEqual(self.win.height(), base_h)

    def test_local_llm_checkboxes_persist_routing(self):
        import json
        for key in ("asus", "i7", "i9", "gpu2"):
            self.assertTrue(self.win.cards[key].use_checkbox.isChecked())
        # Uncheck Lenovo i9 -> persisted to fleet-routing.json and badge shows Excluded
        self.win.cards["i9"].use_checkbox.setChecked(False)
        self.app.processEvents()
        self.assertEqual(self.win.cards["i9"].badge.text(), "Excluded")
        saved = json.loads((Path(self.folder.name) / "fleet-routing.json").read_text())
        self.assertFalse(saved["enabled_slots"]["i9"])
        self.assertTrue(saved["enabled_slots"]["i7"])


if __name__ == "__main__":
    unittest.main()
