"""Fleet-Control UI v3 — Compact Orchestrator Inspection & Setup drawer (exact 460px graph width, NO scroll).

Slides smoothly down from beneath OrchGraphWindow when opened, and slides back up when closed.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import threading
import time
from typing import Any

from PySide6 import QtCore as C, QtWidgets as W

from mcp_server.antigravity_bridge import agy_usage, sdk_status as agy_sdk_status
from orchestrator.app_launcher import ensure_domain_app, probe_all_domains
from orchestrator.pipeline_board import PipelineBoardWindow
from orchestrator.fleet_client import (
    FleetClient,
    codex_limits,
    opencode_active_context,
    sync_agent_to_opencode,
    sync_enabled_endpoints_to_opencode,
)
from orchestrator.orch_graph_window import OrchGraphWindow
from orchestrator.state import atomic_write_json
from orchestrator.ui_gauges import MasterRingGauge, RadialGauge

PANEL_WIDTH = 460

STYLE = """
QWidget { color: #E2E8F0; font-family: Ubuntu Sans, Sans-Serif; font-size: 11px; }
QFrame#shell { background: #0E141B; border: 1px solid #223042; border-radius: 12px; }
QFrame#card { background: #131C27; border: 1px solid #223042; border-radius: 8px; }
QFrame#nodeCard { background: #131C27; border: 1px solid #223042; border-radius: 8px; }
QLabel { background: transparent; border: 0; }
QLabel#section { font-size: 9px; font-weight: 700; color: #94A3B8; letter-spacing: 0.5px; }
QLabel#muted { font-size: 9.5px; color: #94A3B8; }
QComboBox { background: #0E141B; border: 1px solid #334155; border-radius: 5px; padding: 2px 5px; color: #F8FAFC; font-size: 10px; }
QComboBox QAbstractItemView { background: rgba(15, 23, 42, 238); color: #F8FAFC; selection-background-color: #2563EB; selection-color: #FFFFFF; border: 1px solid #475569; }
QPushButton { background: #1E293B; border: 1px solid #334155; color: #E2E8F0; border-radius: 5px; padding: 2px 5px; font-size: 9.5px; font-weight: 700; }
QPushButton:hover { background: #2A3A4F; border-color: #60A5FA; }
QPushButton:pressed { background: #0F172A; }
QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }
"""


class InspectNodeCard(W.QFrame):
    """Compact ~212px node card with 3 circular CPU/RAM/GPU gauges and full controls (no scroll)."""

    def __init__(self, node_id: str, controller: "OrchInspectWindow"):
        super().__init__()
        self.node_id = node_id
        self.ctrl = controller
        self._last_models: list[str] = []
        self._last_loaded = ""
        self.setObjectName("nodeCard")

        lay = W.QVBoxLayout(self)
        lay.setContentsMargins(6, 5, 6, 5)
        lay.setSpacing(4)

        # Row 1: checkbox + dot + live name + badge
        top = W.QHBoxLayout()
        top.setSpacing(4)
        self.use_check = W.QCheckBox()
        self.use_check.clicked.connect(lambda checked: self.ctrl.on_toggle_node(self.node_id, checked))
        top.addWidget(self.use_check)
        self.dot = W.QLabel("●")
        top.addWidget(self.dot)
        self.name_lbl = W.QLabel(node_id)
        self.name_lbl.setStyleSheet("font-weight: 700; font-size: 10.5px; color: #F8FAFC;")
        top.addWidget(self.name_lbl, 1)
        self.badge = W.QLabel("OFF")
        top.addWidget(self.badge)
        lay.addLayout(top)

        # Row 2: 3 compact circular gauges (CPU / RAM / GPU)
        gbox = W.QFrame()
        gbox.setStyleSheet("QFrame { background: #0E141B; border: 1px solid #1E293B; border-radius: 6px; }")
        gl = W.QHBoxLayout(gbox)
        gl.setContentsMargins(2, 2, 2, 2)
        gl.setSpacing(0)
        self.cpu_g = RadialGauge("CPU", "#38BDF8", (56, 54))
        self.ram_g = RadialGauge("RAM", "#22C55E", (56, 54))
        self.gpu_g = RadialGauge("GPU", "#A78BFA", (56, 54))
        gl.addWidget(self.cpu_g)
        gl.addWidget(self.ram_g)
        gl.addWidget(self.gpu_g)
        lay.addWidget(gbox)

        # Row 3: Model dropdown + tok/s
        mrow = W.QHBoxLayout()
        mrow.setSpacing(3)
        self.model_combo = W.QComboBox()
        self.model_combo.setMinimumWidth(80)
        self.model_combo.view().setMinimumWidth(210)
        mrow.addWidget(self.model_combo, 1)
        self.tok_lbl = W.QLabel("")
        self.tok_lbl.setStyleSheet("font-size: 9px; color: #93C5FD; font-family: monospace;")
        mrow.addWidget(self.tok_lbl)
        lay.addLayout(mrow)

        # Row 4: Load / Unload / Probe / Start / Stop (ultra compact single line)
        brow = W.QHBoxLayout()
        brow.setSpacing(3)
        self.load_btn = W.QPushButton("Load")
        self.load_btn.setStyleSheet("QPushButton { background: #4F46E5; border-color: #6366F1; color: #FFF; padding: 2px 4px; } QPushButton:hover { background: #4338CA; } QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }")
        self.load_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "switch_model", self.model_combo.currentText()))
        self.unload_btn = W.QPushButton("Unl")
        self.unload_btn.setToolTip("Unload loaded model")
        self.unload_btn.setStyleSheet("QPushButton { background: #B45309; border-color: #D97706; color: #FFF; padding: 2px 4px; } QPushButton:hover { background: #92400E; } QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }")
        self.unload_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "unload_model", self._last_loaded or self.model_combo.currentText()))
        self.probe_btn = W.QPushButton("Prb")
        self.probe_btn.setToolTip("Probe node (animates in Graph View)")
        self.probe_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "probe"))
        self.start_btn = W.QPushButton("On")
        self.start_btn.setToolTip("Start Ollama service")
        self.start_btn.setStyleSheet("QPushButton { background: #166534; border-color: #22C55E; color: #FFF; padding: 2px 4px; } QPushButton:hover { background: #15803D; } QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }")
        self.start_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "start"))
        self.stop_btn = W.QPushButton("Off")
        self.stop_btn.setToolTip("Stop Ollama service")
        self.stop_btn.setStyleSheet("QPushButton { background: #991B1B; border-color: #EF4444; color: #FFF; padding: 2px 4px; } QPushButton:hover { background: #7F1D1D; } QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }")
        self.stop_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "stop"))
        for b in (self.load_btn, self.unload_btn, self.probe_btn, self.start_btn, self.stop_btn):
            brow.addWidget(b)
        lay.addLayout(brow)

    def update_data(self, n: dict[str, Any]) -> None:
        name = str(n.get("name") or self.node_id)
        self.name_lbl.setText(name)
        self.setToolTip(f"{name} ({n.get('ip', '')})\n{n.get('error') or 'OK'}")
        online = bool(n.get("online"))
        stale = bool(n.get("stale"))
        enabled = bool(n.get("enabled_by_user"))
        locked = online and bool(n.get("agent_online")) and not n.get("orchestrator_control_enabled", True)
        ollama_state = str(n.get("ollama_status") or "offline")
        loaded = list(n.get("loaded_models") or [])
        installed = list(n.get("installed_models") or [])

        if self.use_check.isChecked() != enabled:
            self.use_check.blockSignals(True)
            self.use_check.setChecked(enabled)
            self.use_check.blockSignals(False)

        dot_col = "#FACC15" if stale else ("#22C55E" if online else "#64748B")
        self.dot.setStyleSheet(f"color: {dot_col}; font-size: 9px;")

        active_task = str(n.get("active_task") or "").strip()
        is_running = bool(active_task) or (bool(loaded) and bool(n.get("current_user")))
        if not online:
            self.badge.setText("OFF")
            self.badge.setStyleSheet("background: #7F1D1D; color: #FEE2E2; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        elif not enabled or locked:
            self.badge.setText("LOCK")
            self.badge.setStyleSheet("background: #334155; color: #CBD5E1; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        elif ollama_state != "active":
            self.badge.setText("INV")
            self.badge.setStyleSheet("background: #1E3A5F; color: #BFDBFE; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        elif is_running:
            self.badge.setText(f"RUN:{active_task}" if active_task else "RUN")
            self.badge.setStyleSheet("background: #14532D; color: #86EFAC; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        else:
            self.badge.setText("IDLE")
            self.badge.setStyleSheet("background: #0F3E46; color: #67E8F9; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        self.setStyleSheet(
            "QFrame#nodeCard { background: #13281A; border: 1.5px solid #22C55E; border-radius: 8px; }"
            if (online and enabled and not locked and is_running)
            else ""
        )

        tok_s = float(n.get("tok_s") or 0.0)
        self.tok_lbl.setText(f"{tok_s:.0f}t/s" if tok_s > 0 else "")

        m = n.get("metrics") or {}
        cpu = float(m.get("cpu_percent", 0.0))
        ram = m.get("ram") or {}
        gpu = m.get("gpu") or {}
        self.cpu_g.set_value(cpu if online else 0.0, na=not online)
        self.ram_g.set_value(float(ram.get("percent", 0.0)) if online else 0.0, f"{ram.get('used_gb', 0):.0f}G" if online and ram else "", na=not online)
        if online and gpu.get("available"):
            self.gpu_g.set_value(float(gpu.get("util_percent", 0.0)), f"{gpu.get('vram_used_gb', 0):.1f}G")
        else:
            self.gpu_g.set_value(0.0, "CPU" if online else "", na=True)

        if installed and installed != self._last_models:
            cur = self.model_combo.currentText()
            self.model_combo.blockSignals(True)
            self.model_combo.clear()
            self.model_combo.addItems(installed)
            target = loaded[0] if loaded else (cur if cur in installed else installed[0])
            self.model_combo.setCurrentText(target)
            self.model_combo.blockSignals(False)
            self._last_models = list(installed)
        self._last_loaded = loaded[0] if loaded else ""

        can_ctrl = online and enabled and not locked
        self.start_btn.setEnabled(can_ctrl)
        self.stop_btn.setEnabled(can_ctrl)
        self.load_btn.setEnabled(can_ctrl and bool(installed))
        self.unload_btn.setEnabled(can_ctrl and bool(loaded))


class OrchInspectWindow(W.QWidget):
    """Compact 460px non-scrolling Inspection & Setup drawer sliding down beneath OrchGraphWindow."""

    _snapshot_ready = C.Signal(dict)
    _partial_ready = C.Signal(str, object)
    _feedback_ready = C.Signal(str, bool)
    _node_probe_visual = C.Signal(str, str, str)
    _master_probe_visual = C.Signal(str, str, str)

    def __init__(self, client: FleetClient | None = None, graph_window: OrchGraphWindow | None = None, parent=None):
        super().__init__(parent)
        self.client = client or FleetClient()
        self.graph_win = graph_window
        self._open_pipeline_board_cb = None
        self._cards: dict[str, InspectNodeCard] = {}
        self._last_codex_at = 0.0
        self._codex_cache: dict[str, Any] = {}
        self._last_agy_usage_at = 0.0
        self._agy_usage_cache: dict[str, Any] = {}
        self._poll_lock = threading.Lock()
        self._polling = False
        self._slide_anim: C.QPropertyAnimation | None = None
        self._drag_pos: C.QPoint | None = None

        # Reset closed GUI domains to OFF on startup (clean state after reboot)
        try:
            saved_domains = self.client.store.read().get("enabled_domains") or {}
            for d in probe_all_domains(saved_domains):
                did = d.get("id")
                if did in ("cad", "blender", "pcb") and saved_domains.get(did) and not d.get("app_running"):
                    self.client.store.set_domain(did, False)
        except Exception:
            pass

        self.setWindowTitle("Fleet-Control — Orchestrator Inspection")
        self.setWindowFlags(C.Qt.FramelessWindowHint | C.Qt.Window)
        self.setAttribute(C.Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(PANEL_WIDTH)
        self.setStyleSheet(STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(5, 0, 5, 5)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        root = W.QVBoxLayout(shell)
        root.setContentsMargins(8, 7, 8, 8)
        root.setSpacing(6)

        # Compact Header
        hdr = W.QHBoxLayout()
        hdr.setSpacing(5)
        t = W.QLabel("Inspection & Setup")
        t.setStyleSheet("font-size: 12px; font-weight: 700; color: #F8FAFC;")
        t.setCursor(C.Qt.OpenHandCursor)
        t.setToolTip("Drag to move window")
        hdr.addWidget(t)
        self.mode_badge = W.QLabel("PLAN")
        hdr.addWidget(self.mode_badge)
        hdr.addStretch(1)
        self.abort_btn = W.QPushButton("Stop Run")
        self.abort_btn.setStyleSheet("QPushButton { background: #7F1D1D; border-color: #EF4444; color: #FEE2E2; padding: 2px 6px; } QPushButton:hover { background: #991B1B; }")
        self.abort_btn.clicked.connect(self._on_abort_with_ack)
        hdr.addWidget(self.abort_btn)
        self.clear_flag_btn = W.QPushButton("Clear Flag")
        self.clear_flag_btn.setToolTip("Clear ~/.config/fleet-v2/abort.flag so new runs can proceed")
        self.clear_flag_btn.setStyleSheet("QPushButton { background: #1E293B; border: 1px solid #475569; color: #CBD5E1; padding: 2px 6px; } QPushButton:hover { border-color: #22C55E; color: #DCFCE7; }")
        self.clear_flag_btn.clicked.connect(self._on_clear_abort_flag)
        hdr.addWidget(self.clear_flag_btn)
        self._abort_flag_path = Path.home() / ".config" / "fleet-v2" / "abort.flag"
        self._sync_flag_btn_styles()
        close_btn = W.QPushButton("▲")
        close_btn.setToolTip("Slide up to close")
        close_btn.setFixedWidth(24)
        close_btn.clicked.connect(self.slide_up)
        hdr.addWidget(close_btn)
        root.addLayout(hdr)

        # 4-Button Widget Menu: Analysis | Configure | Pipeline Board | Graph View
        menu_row = W.QHBoxLayout()
        menu_row.setSpacing(5)
        self.analysis_btn = W.QPushButton("Analysis")
        self.analysis_btn.setCheckable(True)
        self.analysis_btn.setToolTip("Show Probe & Refresh Limit buttons on every endpoint")
        self.analysis_btn.clicked.connect(self._on_toggle_analysis_mode)
        self.configure_btn = W.QPushButton("Configure")
        self.configure_btn.setCheckable(True)
        self.configure_btn.setToolTip("Show enable/disable toggles for Online & ZeroTier endpoints")
        self.configure_btn.clicked.connect(self._on_toggle_configure_mode)
        self.status_btn = W.QPushButton("Pipeline Board")
        self.status_btn.setToolTip("Open unified Pipeline Board (Assignment, Verification Gates & Live Status)")
        self.status_btn.clicked.connect(self._on_open_current_status)
        self.graph_view_btn = W.QPushButton("Graph View")
        self.graph_view_btn.setToolTip("Show live Topology Graph (Online left ↔ OpenCode ↔ Local right)")
        self.graph_view_btn.clicked.connect(self._on_toggle_graph_view)
        for b in (self.analysis_btn, self.configure_btn, self.status_btn, self.graph_view_btn):
            menu_row.addWidget(b)
        root.addLayout(menu_row)

        self.online_warn_lbl = W.QLabel("⚠ No online models enabled — click Configure to enable at least one.")
        self.online_warn_lbl.setStyleSheet(
            "background: #78350F; color: #FEF3C7; border: 1px solid #F59E0B; border-radius: 6px; padding: 4px 8px; font-size: 9.5px; font-weight: 700;"
        )
        self.online_warn_lbl.hide()
        root.addWidget(self.online_warn_lbl)

        self._last_snap: dict[str, Any] = {}
        self._pending_parts: set[str] = set()

        # SECTION 1: ONLINE MODELS (Nemotron, OpenAI, Antigravity)
        ol_hdr = W.QLabel("ONLINE MODELS (CLOUD / PRO)")
        ol_hdr.setObjectName("section")
        root.addWidget(ol_hdr)

        mrow = W.QHBoxLayout()
        mrow.setSpacing(5)
        self.master_widgets: dict[str, tuple[W.QFrame, W.QLabel, MasterRingGauge]] = {}
        self._analysis_btns: list[W.QWidget] = []
        self._endpoint_toggles: dict[str, W.QPushButton] = {}
        for mid, label, accent in (
            ("nemotron", "NVIDIA", "#91CF42"),
            ("openai", "OpenAI", "#A78BFA"),
            ("antigravity", "Antigravity", "#22D3EE"),
        ):
            card = W.QFrame()
            card.setObjectName("card")
            cl = W.QHBoxLayout(card)
            cl.setContentsMargins(6, 4, 5, 4)
            cl.setSpacing(4)
            info = W.QVBoxLayout()
            info.setSpacing(2)
            top_l = W.QHBoxLayout()
            top_l.setSpacing(3)
            nl = W.QLabel(f"● {label}")
            nl.setStyleSheet("font-weight: 700; font-size: 10px; color: #F8FAFC;")
            top_l.addWidget(nl)
            top_l.addStretch(1)
            sl = W.QLabel("—")
            sl.setObjectName("muted")
            en_btn = W.QPushButton("Orchestration: ON")
            en_btn.setCheckable(True)
            en_btn.setChecked(True)
            en_btn.setToolTip(f"Enable or disable {label} for Orchestration & OpenCode")
            en_btn.clicked.connect(lambda checked, k=mid: self._on_toggle_online_endpoint(k, checked))
            en_btn.hide()
            self._endpoint_toggles[mid] = en_btn
            btns = W.QHBoxLayout()
            btns.setSpacing(2)
            rb = W.QPushButton("↻")
            rb.setFixedWidth(20)
            rb.clicked.connect(lambda _=False, k=mid: self.on_refresh_master(k) if k != "antigravity" else self.on_probe_antigravity())
            pb = W.QPushButton("Prb")
            pb.clicked.connect(lambda _=False, k=mid: self.on_probe_master(k) if k != "antigravity" else self.on_probe_antigravity())
            rb.hide()
            pb.hide()
            self._analysis_btns.extend([rb, pb])
            btns.addWidget(rb)
            btns.addWidget(pb)
            info.addLayout(top_l)
            info.addWidget(sl)
            info.addWidget(en_btn)
            if mid == "nemotron":
                self.nvidia_model_combo = W.QComboBox()
                self.nvidia_model_combo.setToolTip("Choose which NVIDIA NIM model to use in OpenCode & Fleet")
                self.nvidia_model_combo.addItems([
                    "nvidia/nemotron-3.5-lightning-30b-a3b",
                    "nvidia/nemotron-3.5-super-vl-120b-a12b",
                    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
                    "nvidia/nemotron-3.5-bolt-e4b",
                    "moonshotai/kimi-k3.1-pro",
                    "qwen/qwen4-35b-a3b",
                    "z-ai/glm-5.3-flash",
                    "minimaxai/minimax-m3.1-flash",
                ])
                self.nvidia_model_combo.currentTextChanged.connect(self._on_nvidia_model_changed)
                info.addWidget(self.nvidia_model_combo)
            if mid == "openai":
                self.openai_model_combo = W.QComboBox()
                self.openai_model_combo.setToolTip("Choose which OpenAI model to use in OpenCode & Fleet")
                self.openai_model_combo.addItems([
                    "gpt-6.2-sol",
                    "gpt-6.2-sol-fast",
                    "gpt-6.3-astra",
                    "gpt-6.3-astra-fast",
                    "gpt-6.2-astra",
                    "gpt-6.1-sol",
                    "gpt-6.1-terra",
                    "gpt-6-sol",
                    "gpt-6-luna",
                    "gpt-5.6-luna",
                ])
                self.openai_model_combo.currentTextChanged.connect(self._on_openai_model_changed)
                info.addWidget(self.openai_model_combo)
            if mid == "antigravity":
                self.agy_model_combo = W.QComboBox()
                self.agy_model_combo.setToolTip("Choose which Antigravity model `agy -p` uses")
                self.agy_model_combo.addItems([
                    "default (agy)",
                    "gemini-4-neon-low",
                    "gemini-4-neon-medium",
                    "gemini-4-neon-high",
                    "gemini-4-carbon-medium",
                    "gemini-4-carbon-high",
                    "gemini-helium-medium",
                    "gemini-4-hydrogen-medium",
                    "claude-sonnet-5-5-medium",
                    "claude-opus-5-5-medium",
                ])
                self.agy_model_combo.currentTextChanged.connect(self._on_agy_model_changed)
                info.addWidget(self.agy_model_combo)
            info.addLayout(btns)
            eff_combo = W.QComboBox()
            eff_combo.setToolTip(f"Reasoning effort for {label}")
            eff_combo.addItems(["default", "low", "medium", "high", "xhigh", "max"])
            eff_combo.currentTextChanged.connect(lambda txt, k=mid: self._on_effort_changed(k, txt))
            if not hasattr(self, "_effort_combos"):
                self._effort_combos: dict[str, W.QComboBox] = {}
            self._effort_combos[mid] = eff_combo
            info.addWidget(eff_combo)
            init_model = (
                self.nvidia_model_combo.currentText() if mid == "nemotron"
                else self.openai_model_combo.currentText() if mid == "openai"
                else self.agy_model_combo.currentText()
            )
            self._sync_effort_options(mid, init_model, saved_effort="", persist_fallback=False)
            cl.addLayout(info, 1)
            ring = MasterRingGauge(accent, 42)
            cl.addWidget(ring)
            mrow.addWidget(card)
            self.master_widgets[mid] = (card, sl, ring)
        root.addLayout(mrow)

        # SECTION 2: LOCALLY HOSTED MODELS (DeepSeek DGX + ZeroTier endpoints)
        ll_hdr = W.QLabel("LOCALLY HOSTED MODELS (ZEROTIER)")
        ll_hdr.setObjectName("section")
        root.addWidget(ll_hdr)

        ds_card = W.QFrame()
        ds_card.setObjectName("card")
        ds_l = W.QHBoxLayout(ds_card)
        ds_l.setContentsMargins(6, 4, 5, 4)
        ds_l.setSpacing(6)
        ds_btn = W.QPushButton("Orchestration: ON")
        ds_btn.setCheckable(True)
        ds_btn.setChecked(True)
        ds_btn.setToolTip("Enable or disable DeepSeek DGX for Orchestration & OpenCode")
        ds_btn.clicked.connect(lambda checked: self._on_toggle_online_endpoint("deepseek", checked))
        ds_btn.hide()
        self._endpoint_toggles["deepseek"] = ds_btn
        ds_name = W.QLabel("● DeepSeek DGX")
        ds_name.setStyleSheet("font-weight: 700; font-size: 10px; color: #F8FAFC;")
        ds_sl = W.QLabel("—")
        ds_sl.setObjectName("muted")
        ds_rb = W.QPushButton("↻")
        ds_rb.setFixedWidth(22)
        ds_rb.clicked.connect(lambda: self.on_refresh_master("deepseek"))
        ds_pb = W.QPushButton("Prb")
        ds_pb.clicked.connect(lambda: self.on_probe_master("deepseek"))
        ds_rb.hide()
        ds_pb.hide()
        self._analysis_btns.extend([ds_rb, ds_pb])
        ds_ring = MasterRingGauge("#38BDF8", 38)
        ds_l.addWidget(ds_name)
        ds_l.addWidget(ds_sl)
        ds_l.addStretch(1)
        ds_l.addWidget(ds_btn)
        ds_l.addWidget(ds_rb)
        ds_l.addWidget(ds_pb)
        ds_l.addWidget(ds_ring)
        root.addWidget(ds_card)
        self.master_widgets["deepseek"] = (ds_card, ds_sl, ds_ring)
        self._status_win: PipelineBoardWindow | None = None

        # Work Types / Application MCP row (single tight bar)
        drow = W.QHBoxLayout()
        drow.setSpacing(5)
        self.domain_btns: dict[str, W.QPushButton] = {}
        for did, dlabel in (("coding", "Coding"), ("cad", "CAD"), ("blender", "Blender"), ("pcb", "PCB")):
            b = W.QPushButton(f"● {dlabel}")
            b.setCheckable(True)
            b.clicked.connect(lambda checked, k=did: self._on_toggle_domain(k, checked))
            self.domain_btns[did] = b
            drow.addWidget(b)
        root.addLayout(drow)

        # One-Click Mode Switch / Carry-Forward row
        mrow2 = W.QHBoxLayout()
        mrow2.setSpacing(5)
        self.mode_btns: dict[str, W.QPushButton] = {}
        for mk, mlabel, agent_name in (
            ("plan", "Plan", "fleet-plan"),
            ("execute", "Execute", "fleet-execute"),
            ("analyze", "Analyze", "fleet-analyze"),
        ):
            mb = W.QPushButton(mlabel)
            mb.setToolTip(f"Set default OpenCode mode to {agent_name} and copy handoff trigger")
            mb.clicked.connect(lambda _=False, k=mk, ag=agent_name: self._on_switch_mode(k, ag))
            self.mode_btns[mk] = mb
            mrow2.addWidget(mb)
        root.addLayout(mrow2)

        self.feedback_lbl = W.QLabel("")
        self.feedback_lbl.setStyleSheet("color: #93C5FD; font-size: 9.5px;")
        self.feedback_lbl.hide()
        root.addWidget(self.feedback_lbl)

        # 2-column compact ZeroTier Nodes grid (NO scroll!)
        self.nodes_grid = W.QGridLayout()
        self.nodes_grid.setContentsMargins(0, 0, 0, 0)
        self.nodes_grid.setSpacing(5)
        root.addLayout(self.nodes_grid)

        self._snapshot_ready.connect(self.apply_snapshot)
        self._partial_ready.connect(self._apply_partial)
        self._feedback_ready.connect(self._show_feedback)
        if self.graph_win is not None:
            self._node_probe_visual.connect(self.graph_win.set_node_probe_state)
            self._master_probe_visual.connect(self.graph_win.set_master_probe_state)

        self._timer = C.QTimer(self)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self.poll_async)
        self._timer.start()

        # Fast lightweight 500ms local-state sync so Graph View animates fast tasks immediately
        self._last_fast_sig = ""
        self._fast_timer = C.QTimer(self)
        self._fast_timer.setInterval(500)
        self._fast_timer.timeout.connect(self._fast_sync_active)
        self._fast_timer.start()
        self.poll_async()

    def _sync_timers(self) -> None:
        graph_vis = self.graph_win is not None and self.graph_win.isVisible()
        want_poll = self.isVisible() or graph_vis
        if want_poll:
            if not self._timer.isActive():
                self._timer.start()
            if not self._fast_timer.isActive():
                self._fast_timer.start()
        else:
            self._timer.stop()
            self._fast_timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, "_timer"):
            self._sync_timers()
            self.poll_async()

    def hideEvent(self, event) -> None:
        if hasattr(self, "_timer"):
            # Keep lightweight timers alive if Graph View is still open; otherwise pause.
            self._sync_timers()
        super().hideEvent(event)

    def _filter_stale_active(self, active_map: dict[str, str], state: dict[str, Any]) -> dict[str, str]:
        """Drop active_tasks entries left behind by a crashed/killed run, and enrich
        each active task ID with its live attempt count (e.g. `t5 #3/20`) for Graph View.
        """
        if not active_map:
            return active_map
        paths: list[str] = []
        for p in [state.get("active_plan_path")] + list(state.get("tracked_plans") or []):
            if p and str(p) not in paths:
                paths.append(str(p))
        cache: dict[str, tuple[float, dict[str, tuple[str, int, int]]]] = getattr(self, "_plan_status_cache", {})
        known: dict[str, set[str]] = {}
        attempt_meta: dict[str, tuple[int, int]] = {}
        for p in paths:
            try:
                mt = Path(p).stat().st_mtime
            except OSError:
                continue
            hit = cache.get(p)
            if hit is None or hit[0] != mt:
                try:
                    import json as _json
                    from mcp_server.verify_report import default_retry_budget
                    data = _json.loads(Path(p).read_text(encoding="utf-8"))
                    smap = {
                        str(t.get("id") or ""): (
                            str(t.get("status") or "").lower(),
                            int(t.get("attempts") or 0),
                            int(
                                t.get("retry_budget")
                                if t.get("retry_budget") is not None
                                else default_retry_budget(str(t.get("complexity") or "medium"))
                            ),
                        )
                        for t in data.get("tasks", [])
                    }
                except Exception:
                    continue
                cache[p] = (mt, smap)
                hit = cache[p]
            for tid, (st, att, rb) in hit[1].items():
                known.setdefault(tid, set()).add(st)
                if st == "running" or tid not in attempt_meta:
                    attempt_meta[tid] = (att, rb)
        self._plan_status_cache = cache
        out: dict[str, str] = {}
        for k, v in active_map.items():
            tids = [x.strip() for x in v.split(",") if x.strip()]
            if any((tid not in known) or ("running" in known[tid]) for tid in tids):
                fmt_parts: list[str] = []
                for tid in tids:
                    att, rb = attempt_meta.get(tid, (0, 0))
                    if att > 0 and rb > 0:
                        fmt_parts.append(f"{tid} #{att}/{rb}")
                    elif att > 0:
                        fmt_parts.append(f"{tid} #{att}")
                    else:
                        fmt_parts.append(tid)
                out[k] = ",".join(fmt_parts)
        return out

    def _fast_sync_active(self) -> None:
        if not self._last_snap or "state" not in self._last_snap:
            return
        try:
            st = self.client.store.read()
        except Exception:
            return
        ap = str(st.get("active_plan_path") or "")
        ap_mt = 0.0
        if ap:
            try:
                ap_mt = Path(ap).stat().st_mtime
            except OSError:
                pass
        ns_path = Path.home() / ".config" / "fleet-v2" / "node_stats.json"
        ns_mt = 0.0
        try:
            ns_mt = ns_path.stat().st_mtime
        except OSError:
            pass
        sig = (
            f"{st.get('active_tasks')}|{st.get('active_mode')}|"
            f"{st.get('enabled_online_endpoints')}|{st.get('enabled_nodes')}|"
            f"{st.get('selected_models')}|{st.get('selected_efforts')}|{ap_mt}|{ns_mt}"
        )
        if sig == self._last_fast_sig:
            return
        self._last_fast_sig = sig
        self._last_snap["state"] = st
        self.apply_snapshot(self._last_snap)

    def _anchor_pos(self) -> C.QPoint:
        if self.graph_win is not None and self.graph_win.isVisible():
            return C.QPoint(self.graph_win.x(), self.graph_win.y() + self.graph_win.height() - 2)
        screen = W.QApplication.primaryScreen()
        geo = screen.availableGeometry() if screen else C.QRect(0, 0, 1920, 1080)
        return C.QPoint(geo.right() - PANEL_WIDTH - 14, geo.top() + 12)

    def slide_down(self) -> None:
        self._sync_flag_btn_styles()
        self.adjustSize()
        target = self._anchor_pos()
        if self._slide_anim and self._slide_anim.state() == C.QAbstractAnimation.Running:
            self._slide_anim.stop()
        # Move & show synchronously so GNOME Wayland/XWayland maps cleanly on the VERY FIRST click
        self.move(target)
        self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()
        self.poll_async()

    def _sync_flag_btn_styles(self, cleared_ack: bool = False) -> None:
        flagged = self._abort_flag_path.is_file()
        if flagged:
            self.abort_btn.setText("ABORTED ✓")
            self.abort_btn.setStyleSheet("QPushButton { background: #B91C1C; border: 1.5px solid #FCA5A5; color: #FFFFFF; padding: 2px 6px; font-weight: 700; }")
            self.clear_flag_btn.setText("Clear Flag ●")
            self.clear_flag_btn.setStyleSheet("QPushButton { background: #78350F; border: 1.5px solid #F59E0B; color: #FEF3C7; padding: 2px 6px; font-weight: 700; }")
        elif cleared_ack:
            self.abort_btn.setText("Stop Run")
            self.abort_btn.setStyleSheet("QPushButton { background: #7F1D1D; border: 1px solid #EF4444; color: #FEE2E2; padding: 2px 6px; } QPushButton:hover { background: #991B1B; }")
            self.clear_flag_btn.setText("Cleared ✓")
            self.clear_flag_btn.setStyleSheet("QPushButton { background: #14532D; border: 1.5px solid #22C55E; color: #DCFCE7; padding: 2px 6px; font-weight: 700; }")
        else:
            self.abort_btn.setText("Stop Run")
            self.abort_btn.setStyleSheet("QPushButton { background: #7F1D1D; border: 1px solid #EF4444; color: #FEE2E2; padding: 2px 6px; } QPushButton:hover { background: #991B1B; }")
            self.clear_flag_btn.setText("Clear Flag")
            self.clear_flag_btn.setStyleSheet("QPushButton { background: #1E293B; border: 1px solid #475569; color: #CBD5E1; padding: 2px 6px; } QPushButton:hover { border-color: #22C55E; color: #DCFCE7; }")

    def _on_abort_with_ack(self) -> None:
        self.on_abort_workflow()
        self._sync_flag_btn_styles(cleared_ack=False)

    def _on_clear_abort_flag(self) -> None:
        try:
            self._abort_flag_path.unlink(missing_ok=True)
            self._show_feedback("Abort flag cleared — ready to run next batch.", ok=True)
        except Exception as exc:
            self._show_feedback(f"Failed to clear abort flag: {exc}", ok=False)
        self._sync_flag_btn_styles(cleared_ack=True)
        C.QTimer.singleShot(2500, self._sync_flag_btn_styles)

    def slide_up(self) -> None:
        if not self.isVisible():
            return
        start = self.pos()
        end = C.QPoint(start.x(), start.y() - 36)
        if self._slide_anim and self._slide_anim.state() == C.QAbstractAnimation.Running:
            self._slide_anim.stop()
        anim = C.QPropertyAnimation(self, b"pos", self)
        anim.setDuration(190)
        anim.setStartValue(start)
        anim.setEndValue(end)
        anim.setEasingCurve(C.QEasingCurve.InCubic)
        anim.finished.connect(self.hide)
        self._slide_anim = anim
        anim.start()

    def _show_feedback(self, msg: str, ok: bool = True) -> None:
        self.feedback_lbl.setText(msg)
        self.feedback_lbl.setStyleSheet(f"color: {'#86EFAC' if ok else '#FCA5A5'}; font-size: 9.5px;")
        self.feedback_lbl.show()
        self.adjustSize()

    def _style_domain_btn(self, btn: W.QPushButton, label: str, enabled: bool, status: str, app_running: bool) -> None:
        btn.setText(f"● {label}")
        if status == "ready" and enabled:
            fg, border, bg = "#22C55E", "#22C55E", "#13281A"
        elif app_running and status in ("starting", "no_socket", "stopped"):
            fg, border, bg = "#FACC15", "#EAB308", "#2A2310"
        elif enabled:
            fg, border, bg = "#EF4444", "#DC2626", "#2A161A"
        else:
            fg, border, bg = "#94A3B8", "#243345", "#111822"
        btn.setStyleSheet(f"QPushButton {{ background: {bg}; border: 1px solid {border}; color: {fg}; border-radius: 5px; padding: 3px 6px; font-size: 10px; font-weight: 700; }}")

    def _on_toggle_domain(self, domain_id: str, checked: bool) -> None:
        def _work():
            self.client.store.set_domain(domain_id, checked)
            if checked and domain_id != "coding":
                res = ensure_domain_app(domain_id)
                self._feedback_ready.emit(res.get("detail") or res.get("error") or domain_id, bool(res.get("ok")))
            else:
                self._feedback_ready.emit(f"{domain_id.upper()} {'enabled' if checked else 'disabled (app kept open)'}", True)
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def on_select_master(self, master_id: str) -> None:
        if hasattr(self.client, "set_master_synced"):
            ok, msg = self.client.set_master_synced(master_id)
            self._show_feedback(f"Master -> {master_id.upper()} ({'synced' if ok else msg})", ok)
        else:
            self.client.store.set_master(master_id)
        self.poll_async()

    def on_refresh_master(self, master_id: str | None = None) -> None:
        if master_id in (None, "openai"):
            self._last_codex_at = 0.0
        self._show_feedback("Refreshing…", True)
        self.poll_async()

    def on_probe_master(self, master_id: str) -> None:
        self._show_feedback(f"Probing {master_id.upper()}…", True)
        self._master_probe_visual.emit(master_id, "probing", "probing…")

        def _work():
            t0 = time.monotonic()
            res = self.client.probe_master(master_id) if hasattr(self.client, "probe_master") else {"ok": True, "message": "OK"}
            elapsed = time.monotonic() - t0
            if elapsed < 0.9:
                time.sleep(0.9 - elapsed)
            ok = bool(res.get("ok"))
            rtt = res.get("rtt_ms")
            if ok:
                txt = f"AUTH OK · {rtt}ms" if rtt is not None else "AUTH OK"
                self._master_probe_visual.emit(master_id, "pass", txt)
            else:
                err = str(res.get("error") or res.get("message") or "ERR")
                short = "HTTP 401" if "401" in err else ("NO RESP" if "Unreach" in err else err[:16])
                self._master_probe_visual.emit(master_id, "fail", short)
            self._feedback_ready.emit(f"{master_id.upper()}: {res.get('message') or res.get('error')}", ok)
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def on_toggle_node(self, node_id: str, enabled: bool) -> None:
        self.client.store.set_node_enabled(node_id, enabled)
        self._show_feedback(f"{node_id} {'enabled' if enabled else 'excluded'}", True)
        self.poll_async()

    def on_node_action(self, node_id: str, action: str, model: str = "") -> None:
        self._show_feedback(f"{action} on {node_id}…", True)

        def _work():
            if action in ("refresh", "probe"):
                if action == "probe":
                    self._node_probe_visual.emit(node_id, "probing", "probing…")
                cfg = self.client.find_node(node_id) if hasattr(self.client, "find_node") else None
                if cfg:
                    en_map = self.client.store.read().get("enabled_nodes", {})
                    t0 = time.monotonic()
                    pr = self.client.probe_node(cfg, en_map, timeout=3.0, is_probe=(action == "probe"))
                    rtt = round((time.monotonic() - t0) * 1000)
                    # Keep the probing data-flow animation visible for at least 0.9s before blinking result
                    if action == "probe":
                        elapsed = time.monotonic() - t0
                        if elapsed < 0.9:
                            time.sleep(0.9 - elapsed)
                    ok = bool(pr.get("agent_online")) and bool(pr.get("online"))
                    err = str(pr.get("error") or "")
                    if action == "probe":
                        if ok:
                            self._node_probe_visual.emit(node_id, "pass", f"AUTH OK · {rtt}ms")
                        else:
                            short = "HTTP 401" if "401" in err else ("NO RESP" if not pr.get("online") else (err[:16] or "ERR"))
                            self._node_probe_visual.emit(node_id, "fail", short)
                    self._feedback_ready.emit(f"{pr.get('name', node_id)}: {'online' if pr.get('online') else 'offline'} · {rtt}ms", bool(pr.get("online")))
                self.poll_async()
                return
            res = self.client.node_action(node_id, action, model=model or None)
            self._feedback_ready.emit(f"{node_id}: {res.get('message') or res.get('error') or 'done'}", bool(res.get("ok")))
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def on_abort_workflow(self) -> None:
        def _work():
            flag = Path.home() / ".config" / "fleet-v2" / "abort.flag"
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text(str(time.time()), encoding="utf-8")
            rel = 0
            for n in self.client.get_all_nodes(timeout=1.5):
                if n.get("online") and n.get("agent_online"):
                    try:
                        self.client.node_action(str(n["id"]), "release")
                        rel += 1
                    except Exception:
                        pass
            time.sleep(0.5)
            flag.unlink(missing_ok=True)
            self._feedback_ready.emit(f"Signaled abort · released {rel} node(s)", True)
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def _apply_partial(self, key: str, value: Any) -> None:
        self._pending_parts.discard(key)
        snap = dict(self._last_snap)
        if key == "base" and isinstance(value, dict):
            snap.update(value)
        else:
            snap[key] = value
        self._last_snap = snap
        if snap.get("state"):
            self.apply_snapshot(snap)

    def poll_async(self) -> None:
        with self._poll_lock:
            if self._polling:
                return
            self._polling = True
            now = time.monotonic()
            need_codex = (now - self._last_codex_at) >= 60.0 or not self._codex_cache
            need_agy_u = (now - self._last_agy_usage_at) >= 60.0 or not self._agy_usage_cache
            codex_snap = dict(self._codex_cache)
            agy_snap = dict(self._agy_usage_cache)
        parts = {"base", "nodes"}
        if need_codex:
            parts.add("codex")
        if need_agy_u:
            parts.add("agy_usage")
        self._pending_parts = set(parts)

        def _fetch_base() -> None:
            try:
                state = self.client.store.read()
                master = self.client.get_active_master()
                all_masters = self.client.get_all_masters() if hasattr(self.client, "get_all_masters") else [master]
                domains = probe_all_domains(state.get("enabled_domains") or {})
                agy_st = agy_sdk_status()
                self._partial_ready.emit("base", {
                    "state": state,
                    "master": master,
                    "all_masters": all_masters,
                    "domains": domains,
                    "antigravity": agy_st,
                    "codex": codex_snap,
                    "agy_usage": agy_snap,
                })
            except Exception:
                self._partial_ready.emit("base", {})

        def _fetch_nodes() -> None:
            try:
                nodes = self.client.get_all_nodes()
                self._partial_ready.emit("nodes", nodes)
            except Exception:
                self._partial_ready.emit("nodes", self._last_snap.get("nodes") or [])
            finally:
                with self._poll_lock:
                    self._polling = False

        def _fetch_agy_usage() -> None:
            try:
                au = agy_usage()
                with self._poll_lock:
                    if au:
                        self._agy_usage_cache = au
                    self._last_agy_usage_at = time.monotonic()
                    out_au = dict(self._agy_usage_cache)
            except Exception:
                with self._poll_lock:
                    out_au = dict(self._agy_usage_cache)
            self._partial_ready.emit("agy_usage", out_au)

        def _fetch_codex() -> None:
            try:
                cx = codex_limits()
                with self._poll_lock:
                    if cx:
                        self._codex_cache = cx
                    self._last_codex_at = time.monotonic()
                    out_cx = dict(self._codex_cache)
            except Exception:
                with self._poll_lock:
                    out_cx = dict(self._codex_cache)
            self._partial_ready.emit("codex", out_cx)

        threading.Thread(target=_fetch_base, daemon=True).start()
        threading.Thread(target=_fetch_nodes, daemon=True).start()
        if need_agy_u:
            threading.Thread(target=_fetch_agy_usage, daemon=True).start()
        if need_codex:
            threading.Thread(target=_fetch_codex, daemon=True).start()

    def apply_snapshot(self, snap: dict[str, Any]) -> None:
        state = snap["state"]
        mid = str((snap.get("master") or {}).get("id") or "deepseek")
        mode = str(state.get("active_mode") or "plan").upper()
        self.mode_badge.setText(mode)
        mcols = {"PLAN": ("#1E3A8A", "#BFDBFE"), "EXECUTE": ("#14532D", "#86EFAC"), "ANALYZE": ("#4C1D95", "#DDD6FE"), "AUTO-PLAN": ("#0E4F6E", "#7DD3FC"), "AUTO-EXECUTE": ("#14532D", "#86EFAC"), "AUTO-VERIFY": ("#4C1D95", "#DDD6FE")}
        mbg, mfg = mcols.get(mode, ("#1E3A8A", "#BFDBFE"))
        self.mode_badge.setStyleSheet(f"background: {mbg}; color: {mfg}; border-radius: 4px; padding: 1px 6px; font-size: 9px; font-weight: 700;")
        agy = snap.get("antigravity") or {}

        by_id = {m.get("id"): m for m in (snap.get("all_masters") or []) if m.get("id")}
        cx = snap.get("codex") or {}
        en_online = state.get("enabled_online_endpoints") or {}
        any_online_enabled = any(en_online.get(k, True) for k in ("nemotron", "openai", "antigravity"))
        self.online_warn_lbl.setVisible(not any_online_enabled)
        accents = {"deepseek": "#38BDF8", "nemotron": "#91CF42", "openai": "#A78BFA", "antigravity": "#22D3EE"}
        for key, (card, sl, ring) in self.master_widgets.items():
            en = bool(en_online.get(key, True))
            tbtn = self._endpoint_toggles.get(key)
            if tbtn is not None:
                if tbtn.isChecked() != en:
                    tbtn.blockSignals(True)
                    tbtn.setChecked(en)
                    tbtn.blockSignals(False)
                self._style_orch_toggle(tbtn, en)
            acc = accents[key]
            m_info = by_id.get(key) or {}
            active_tasks_map = state.get("active_tasks") or {}
            active_task_for_key = str(active_tasks_map.get(key) or "")
            is_live_active = bool((m_info.get("live_usage") or {}).get("active")) or bool(active_task_for_key)
            if key == "antigravity":
                is_live_active = bool(active_task_for_key)
            border_col = acc if (is_live_active and en) else ("#223042" if en else "#1E293B")
            bg_col = "#16263A" if (is_live_active and en) else "#131C27"
            qss = f"QFrame#card {{ background: {bg_col}; border: 1.5px solid {border_col}; border-radius: 8px; }}"
            if card.property("_last_qss") != qss:
                card.setProperty("_last_qss", qss)
                card.setStyleSheet(qss)
            if key == "antigravity":
                is_ok = bool(agy.get("available"))
                active_agy = str((state.get("active_tasks") or {}).get("antigravity") or "")
                sel_agy = str((state.get("selected_models") or {}).get("antigravity") or "default (agy)")
                if hasattr(self, "agy_model_combo") and self.agy_model_combo.currentText() != sel_agy:
                    self.agy_model_combo.blockSignals(True)
                    idx = self.agy_model_combo.findText(sel_agy)
                    if idx >= 0:
                        self.agy_model_combo.setCurrentIndex(idx)
                    self.agy_model_combo.blockSignals(False)
                self._sync_effort_options(
                    "antigravity",
                    sel_agy,
                    saved_effort=str((state.get("selected_efforts") or {}).get("antigravity") or ""),
                    persist_fallback=True,
                )
                au = snap.get("agy_usage") or {}
                if active_agy:
                    sl.setText(f"RUN: {active_agy}")
                    ring.set_data(100.0, "RUN", "agy", "#22C55E", active=True)
                    card.setStyleSheet("QFrame#card { background: #13281A; border: 1.5px solid #22C55E; border-radius: 8px; }")
                elif is_ok and "5h_avail" in au:
                    h5 = float(au["5h_avail"])
                    wk = au.get("week_avail", "—")
                    sl.setText(f"Wk {wk}%")
                    ring.set_data(h5, f"{h5:.0f}%", "5h", acc, active=en)
                    tip = (
                        f"Gemini: 5h {au.get('gemini_5h_avail', '—')}% · Wk {au.get('gemini_week_avail', '—')}%\n"
                        f"Claude/GPT: 5h {au.get('claude_gpt_5h_avail', '—')}% · Wk {au.get('claude_gpt_week_avail', '—')}%"
                    )
                    card.setToolTip(tip)
                else:
                    sl.setText("agy-cli Ready" if is_ok else ("Cooldown" if float(agy.get("cooldown_remaining_s") or 0) > 0 else "Offline"))
                    ring.set_data(100.0 if is_ok else 0.0, "OK" if is_ok else "OFF", "agy", acc, active=is_ok and en)
                continue
            m = by_id.get(key) or {}
            live = m.get("live_usage") or {}
            rate = float(live.get("rate") or 0.0)
            if key == "nemotron" and hasattr(self, "nvidia_model_combo"):
                sel_nv = str((state.get("selected_models") or {}).get("nemotron") or "nvidia/nemotron-3.5-lightning-30b-a3b")
                if self.nvidia_model_combo.currentText() != sel_nv:
                    self.nvidia_model_combo.blockSignals(True)
                    idx = self.nvidia_model_combo.findText(sel_nv)
                    if idx >= 0:
                        self.nvidia_model_combo.setCurrentIndex(idx)
                    self.nvidia_model_combo.blockSignals(False)
            if key == "openai" and hasattr(self, "openai_model_combo"):
                sel_oa = str((state.get("selected_models") or {}).get("openai") or "gpt-6.2-sol")
                if self.openai_model_combo.currentText() != sel_oa:
                    self.openai_model_combo.blockSignals(True)
                    idx = self.openai_model_combo.findText(sel_oa)
                    if idx >= 0:
                        self.openai_model_combo.setCurrentIndex(idx)
                    self.openai_model_combo.blockSignals(False)
            if hasattr(self, "_effort_combos") and key in self._effort_combos:
                cur_m = (
                    self.nvidia_model_combo.currentText() if (key == "nemotron" and hasattr(self, "nvidia_model_combo"))
                    else self.openai_model_combo.currentText() if (key == "openai" and hasattr(self, "openai_model_combo"))
                    else ""
                )
                self._sync_effort_options(
                    key,
                    cur_m,
                    saved_effort=str((state.get("selected_efforts") or {}).get(key) or ""),
                    persist_fallback=True,
                )
            if key == "openai" and "5h_avail" in cx:
                avail = float(cx.get("5h_avail", 0))
                sl.setText(f"RUN: {active_task_for_key}" if active_task_for_key else f"Wk {cx.get('week_avail', '—')}%")
                ring.set_data(avail, "RUN" if active_task_for_key else f"{avail:.0f}%", "5h", "#22C55E" if active_task_for_key else acc, active=is_live_active and en)
            else:
                sl.setText(f"RUN: {active_task_for_key}" if active_task_for_key else f"{live.get('total_requests', 0)} req")
                ring.set_data(
                    100.0 if active_task_for_key else min(100.0, rate / 2.0),
                    "RUN" if active_task_for_key else (f"{rate:.0f}" if rate else "—"),
                    "" if active_task_for_key else ("t/s" if rate else ""),
                    "#22C55E" if active_task_for_key else acc,
                    active=is_live_active and en,
                )

        for d in (snap.get("domains") or []):
            did = str(d.get("id") or "")
            btn = self.domain_btns.get(did)
            if not btn:
                continue
            en = bool(d.get("enabled"))
            if btn.isChecked() != en:
                btn.blockSignals(True)
                btn.setChecked(en)
                btn.blockSignals(False)
            self._style_domain_btn(btn, str(d.get("label") or did.title()), en, str(d.get("status") or "stopped"), bool(d.get("app_running")))
            btn.setToolTip(f"{d.get('label', did)} [{str(d.get('status', '')).upper()}]\n{d.get('detail', '')}")

        self._style_mode_btns(mode, str(state.get("next_mode_hint") or ""))

        from orchestrator.state import load_json_safe
        node_stats = load_json_safe(Path.home() / ".config" / "fleet-v2" / "node_stats.json", {})
        if not isinstance(node_stats, dict):
            node_stats = {}

        active_tasks_map = self._filter_stale_active(
            {str(k).lower(): str(v) for k, v in (state.get("active_tasks") or {}).items() if v},
            state,
        )
        nodes = [dict(n) for n in (snap.get("nodes") or [])]
        for n in nodes:
            nid_l = str(n.get("id") or "").lower()
            nname_l = str(n.get("name") or "").lower()
            nip_l = str(n.get("ip") or "").lower()
            n["active_task"] = active_tasks_map.get(nid_l) or active_tasks_map.get(nname_l) or active_tasks_map.get(nip_l) or ""
            ns_entry = node_stats.get(str(n.get("id") or "")) or node_stats.get(nid_l) or {}
            if isinstance(ns_entry, dict):
                if float(ns_entry.get("tok_s") or 0.0) > 0:
                    n["tok_s"] = float(ns_entry["tok_s"])
                if int(ns_entry.get("completion_tokens") or 0) > 0:
                    n["tokens"] = int(ns_entry["completion_tokens"])
        nodes.sort(key=lambda n: (0 if n.get("enabled_by_user") else 1, 0 if n.get("online") else 1, str(n.get("name") or n.get("id")).lower()))
        for idx, n in enumerate(nodes):
            nid = str(n["id"])
            if nid not in self._cards:
                self._cards[nid] = InspectNodeCard(nid, self)
            card = self._cards[nid]
            card.update_data(n)
            self.nodes_grid.addWidget(card, idx // 2, idx % 2)

        if self.graph_win is not None:
            sel_models = state.get("selected_models") or {}
            sel_efforts = state.get("selected_efforts") or {}
            default_models = {
                "nemotron": "nvidia/nemotron-3.5-lightning-30b-a3b",
                "openai": "gpt-6.2-sol",
                "antigravity": "default (agy)",
            }
            masters_for_graph: list[dict[str, Any]] = []
            for m in (snap.get("all_masters") or []):
                mid_k = str(m.get("id") or "").lower()
                if mid_k == "antigravity":
                    continue
                m_copy = dict(m)
                lu = dict(m_copy.get("live_usage") or {})
                lu["enabled"] = bool(en_online.get(mid_k, True))
                lu["model"] = str(sel_models.get(mid_k) or default_models.get(mid_k) or "")
                lu["effort"] = str(sel_efforts.get(mid_k) or "default")
                ns_m = node_stats.get(mid_k) or {}
                if isinstance(ns_m, dict):
                    if float(ns_m.get("tok_s") or 0.0) > 0 and float(lu.get("rate") or 0.0) <= 0:
                        lu["rate"] = float(ns_m["tok_s"])
                    elif float(ns_m.get("tok_s") or 0.0) > 0 and (active_tasks_map.get(mid_k) or ""):
                        lu["rate"] = float(ns_m["tok_s"])
                    if int(ns_m.get("completion_tokens") or 0) > 0:
                        lu["tokens"] = int(ns_m["completion_tokens"])
                atask = active_tasks_map.get(mid_k) or ""
                if atask and lu["enabled"]:
                    lu["active"] = True
                    lu["task"] = atask
                elif not lu["enabled"]:
                    lu["active"] = False
                    lu["task"] = ""
                m_copy["live_usage"] = lu
                masters_for_graph.append(m_copy)
            agy_en = bool(en_online.get("antigravity", True))
            active_agy = (active_tasks_map.get("antigravity") or "") if agy_en else ""
            ns_agy = node_stats.get("antigravity") or {}
            masters_for_graph.append({
                "id": "antigravity",
                "label": "Antigravity",
                "live_usage": {
                    "enabled": agy_en,
                    "active": bool(active_agy),
                    "task": active_agy,
                    "rate": float(ns_agy.get("tok_s") or 0.0) if isinstance(ns_agy, dict) else 0.0,
                    "tokens": int(ns_agy.get("completion_tokens") or 0) if isinstance(ns_agy, dict) else 0,
                    "model": str(sel_models.get("antigravity") or default_models["antigravity"]),
                    "effort": str(sel_efforts.get("antigravity") or "default"),
                },
            })
            self.graph_win.update_state(mid, mode, masters_for_graph, nodes)
        if self.isVisible():
            self.adjustSize()

    def _style_mode_btns(self, mode_upper: str, next_hint: str) -> None:
        base_labels = {"plan": "Plan", "execute": "Execute", "analyze": "Analyze"}
        hint = next_hint.lower()
        active_key = mode_upper.lower()
        for key, btn in self.mode_btns.items():
            label = base_labels[key]
            is_next = (
                (hint == "execute" and key == "execute")
                or (hint == "analyze" and key == "analyze")
                or (hint == "fix-execute" and key == "execute")
            )
            if hint == "fix-execute" and key == "execute":
                btn.setText("↩ Fix in Execute")
                btn.setStyleSheet("QPushButton { background: #78350F; border: 1.5px solid #F59E0B; color: #FEF3C7; border-radius: 5px; padding: 2px 5px; font-size: 9.5px; font-weight: 700; }")
            elif is_next:
                col = "#22C55E" if key == "execute" else "#A78BFA"
                bg = "#14532D" if key == "execute" else "#4C1D95"
                btn.setText(f"▶ {label}")
                btn.setStyleSheet(f"QPushButton {{ background: {bg}; border: 1.5px solid {col}; color: #F8FAFC; border-radius: 5px; padding: 2px 5px; font-size: 9.5px; font-weight: 700; }}")
            elif key == active_key:
                btn.setText(f"● {label}")
                btn.setStyleSheet("QPushButton { background: #1E3A5F; border: 1px solid #3B82F6; color: #DBEAFE; border-radius: 5px; padding: 2px 5px; font-size: 9.5px; font-weight: 700; }")
            else:
                btn.setText(label)
                btn.setStyleSheet("QPushButton { background: #131C27; border: 1px solid #223042; color: #94A3B8; border-radius: 5px; padding: 2px 5px; font-size: 9.5px; font-weight: 600; }")

    def _on_switch_mode(self, mode_key: str, agent_name: str) -> None:
        hint = str(self.client.store.read().get("next_mode_hint") or "").lower()
        target_state_mode = mode_key
        self.client.store.update(active_mode=target_state_mode, next_mode_hint="")
        ok, msg = sync_agent_to_opencode(agent_name)
        triggers = {
            "plan": "Plan this task and save .fleet/plan.json",
            "execute": "fix the failing checks in .fleet/plan.json" if hint == "fix-execute" else "go",
            "analyze": "verify",
        }
        trig = triggers.get(mode_key, "")
        if trig:
            try:
                W.QApplication.clipboard().setText(trig)
            except Exception:
                pass
        clip_note = f' · copied "{trig}"' if trig else ""
        self._show_feedback(f"{msg}{clip_note}" if ok else f"Mode {agent_name}: {msg}{clip_note}")
        self.poll_async()

    def _style_orch_toggle(self, btn: W.QPushButton, enabled: bool) -> None:
        is_ds = btn is self._endpoint_toggles.get("deepseek")
        label = ("Orchestration: ON" if enabled else "Orchestration: OFF") if is_ds else ("Orch: ON" if enabled else "Orch: OFF")
        if enabled:
            btn.setText(label)
            btn.setStyleSheet(
                "QPushButton { background: #14532D; border: 1px solid #22C55E; color: #DCFCE7; border-radius: 5px; padding: 1px 4px; font-size: 8.5px; font-weight: 700; }"
                "QPushButton:hover { background: #166534; }"
            )
        else:
            btn.setText(label)
            btn.setStyleSheet(
                "QPushButton { background: #1E293B; border: 1px solid #475569; color: #94A3B8; border-radius: 5px; padding: 1px 4px; font-size: 8.5px; font-weight: 700; }"
                "QPushButton:hover { border-color: #60A5FA; color: #E2E8F0; }"
            )

    def _on_toggle_analysis_mode(self, checked: bool) -> None:
        for w in self._analysis_btns:
            w.setVisible(checked)
        show_toggles = checked or self.configure_btn.isChecked()
        for btn in self._endpoint_toggles.values():
            btn.setVisible(show_toggles)
        self.adjustSize()

    def _on_toggle_configure_mode(self, checked: bool) -> None:
        show_toggles = checked or self.analysis_btn.isChecked()
        for btn in self._endpoint_toggles.values():
            btn.setVisible(show_toggles)
        self.adjustSize()

    def _on_toggle_online_endpoint(self, endpoint_id: str, enabled: bool) -> None:
        st = self.client.store.set_online_endpoint_enabled(endpoint_id, enabled)
        ok, msg = sync_enabled_endpoints_to_opencode(st.get("enabled_online_endpoints") or {})
        self._show_feedback(msg if ok else f"Sync error: {msg}", ok=ok)
        self.poll_async()

    def _sync_effort_options(
        self,
        endpoint_id: str,
        model_name: str,
        saved_effort: str | None = None,
        persist_fallback: bool = True,
    ) -> None:
        """Rebuild an online endpoint's effort dropdown to only show options supported by `model_name`."""
        from orchestrator.state import sanitize_effort_for_model, supported_efforts_for_model

        ec = getattr(self, "_effort_combos", {}).get(endpoint_id)
        if ec is None:
            return
        valid = supported_efforts_for_model(endpoint_id, model_name)
        if not valid:
            valid = ["default"]

        cur_items = [ec.itemText(i) for i in range(ec.count())]
        cur_eff_raw = (
            saved_effort
            if saved_effort is not None
            else ("" if ec.currentText().strip().lower() == "default" else ec.currentText().strip().lower())
        )
        sanitized = sanitize_effort_for_model(endpoint_id, model_name, cur_eff_raw)
        target_label = sanitized if (sanitized and sanitized in valid) else valid[0]

        ec.blockSignals(True)
        if cur_items != valid:
            ec.clear()
            ec.addItems(valid)
        idx = ec.findText(target_label)
        if idx >= 0 and ec.currentIndex() != idx:
            ec.setCurrentIndex(idx)
        ec.blockSignals(False)

        locked = len(valid) <= 1
        ec.setEnabled(not locked)
        if locked:
            if endpoint_id == "antigravity" and any(
                model_name.strip().lower().endswith(f"-{lvl}") for lvl in ("low", "medium", "high", "xhigh", "max")
            ):
                ec.setToolTip(f"Effort is baked into '{model_name}' — no separate --effort flag allowed")
            else:
                ec.setToolTip(f"'{model_name}' supports default reasoning only (no extra effort variants)")
        else:
            ec.setToolTip(f"Supported reasoning effort for {model_name}: {', '.join(valid)}")

        if persist_fallback and cur_eff_raw and cur_eff_raw != "default" and sanitized != cur_eff_raw:
            try:
                self.client.store.set_endpoint_effort(endpoint_id, sanitized)
            except Exception:
                pass

    def _on_agy_model_changed(self, text: str) -> None:
        val = "" if text.startswith("default") else text.strip()
        self.client.store.set_node_model("antigravity", val)
        self._sync_effort_options("antigravity", text.strip(), persist_fallback=True)
        self._show_feedback(f"Antigravity model -> {val or 'agy default'}", ok=True)

    def _on_nvidia_model_changed(self, text: str) -> None:
        val = text.strip()
        if not val:
            return
        self.client.store.set_node_model("nemotron", val)
        self._sync_effort_options("nemotron", val, persist_fallback=True)
        # Keep config/masters.json & opencode.json in sync
        try:
            import json
            mp = Path(__file__).resolve().parent.parent / "config" / "masters.json"
            if mp.is_file():
                mcfg = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(mcfg.get("masters", {}).get("nemotron"), dict):
                    mcfg["masters"]["nemotron"]["model"] = val
                    atomic_write_json(mp, mcfg)
            oc = Path.home() / ".config" / "opencode" / "opencode.json"
            if oc.is_file():
                ocfg = json.loads(oc.read_text(encoding="utf-8"))
                if str(ocfg.get("model") or "").startswith("nvidia/"):
                    full_ref = val if val.startswith("nvidia/") else f"nvidia/{val}"
                    ocfg["model"] = full_ref
                    atomic_write_json(oc, ocfg)
        except Exception as exc:
            self._show_feedback(f"NVIDIA sync error: {exc}", ok=False)
            return
        self._show_feedback(f"NVIDIA model -> {val}", ok=True)

    def _on_openai_model_changed(self, text: str) -> None:
        val = text.strip()
        if not val:
            return
        self.client.store.set_node_model("openai", val)
        self._sync_effort_options("openai", val, persist_fallback=True)
        try:
            import json
            mp = Path(__file__).resolve().parent.parent / "config" / "masters.json"
            if mp.is_file():
                mcfg = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(mcfg.get("masters", {}).get("openai"), dict):
                    mcfg["masters"]["openai"]["model"] = val
                    atomic_write_json(mp, mcfg)
            oc = Path.home() / ".config" / "opencode" / "opencode.json"
            if oc.is_file():
                ocfg = json.loads(oc.read_text(encoding="utf-8"))
                if str(ocfg.get("model") or "").startswith("openai/"):
                    full_ref = val if val.startswith("openai/") else f"openai/{val}"
                    ocfg["model"] = full_ref
                    atomic_write_json(oc, ocfg)
        except Exception as exc:
            self._show_feedback(f"OpenAI sync error: {exc}", ok=False)
            return
        self._show_feedback(f"OpenAI model -> {val}", ok=True)

    def _on_effort_changed(self, endpoint_id: str, text: str) -> None:
        val = "" if text.strip().lower() == "default" else text.strip().lower()
        self.client.store.set_endpoint_effort(endpoint_id, val)
        self._show_feedback(f"{endpoint_id} effort -> {val or 'default'}", ok=True)

    def on_probe_antigravity(self) -> None:
        self._master_probe_visual.emit("antigravity", "probing", "Probing…")
        self._show_feedback("Probing Antigravity (agy-cli)...", ok=True)

        def _work() -> None:
            t0 = time.monotonic()
            st = agy_sdk_status()
            ver = ""
            if st.get("available") and st.get("agy_cli"):
                try:
                    proc = subprocess.run(
                        [st["agy_cli"], "--version"],
                        capture_output=True,
                        text=True,
                        timeout=4.0,
                    )
                    if proc.returncode == 0:
                        ver = (proc.stdout or "").strip()
                    else:
                        st = dict(st, available=False, message=f"agy exited {proc.returncode}")
                except Exception as exc:
                    st = dict(st, available=False, message=f"agy probe error: {exc}")
            # Ensure the animated data-flow particles are clearly visible like network probes
            rem = 0.85 - (time.monotonic() - t0)
            if rem > 0:
                time.sleep(rem)
            if st.get("available"):
                self._agy_usage_cache = agy_usage()
                self._last_agy_usage_at = time.monotonic()
                label = f"PASS · v{ver}" if ver else "PASS · agy-cli"
                h5 = self._agy_usage_cache.get("5h_avail")
                wk = self._agy_usage_cache.get("week_avail")
                qtxt = f" · 5h {h5}% / Wk {wk}%" if h5 is not None else ""
                msg = f"Antigravity Probe PASS ({ver or 'agy-cli ready'}{qtxt})"
                self._master_probe_visual.emit("antigravity", "pass", label)
                self._feedback_ready.emit(msg, True)
            elif float(st.get("cooldown_remaining_s") or 0) > 0:
                cd = int(round(float(st["cooldown_remaining_s"])))
                msg = f"Antigravity in quota cooldown ({cd}s remaining)"
                self._master_probe_visual.emit("antigravity", "fail", f"CD {cd}s")
                self._feedback_ready.emit(msg, False)
            else:
                msg = f"Antigravity Probe FAIL: {st.get('message', 'agy-cli unavailable')}"
                self._master_probe_visual.emit("antigravity", "fail", "OFFLINE")
                self._feedback_ready.emit(msg, False)
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def _on_open_current_status(self) -> None:
        cb = getattr(self, "_open_pipeline_board_cb", None)
        if callable(cb):
            cb()
            return
        if self._status_win is None:
            self._status_win = PipelineBoardWindow(store=self.client.store, client=self.client)
        else:
            self._status_win.refresh(force=True)
        self._status_win.show()
        self._status_win.raise_()
        self._status_win.activateWindow()

    def _on_toggle_graph_view(self) -> None:
        if self.graph_win is None:
            return
        if self.graph_win.isVisible():
            self.graph_win.hide()
        else:
            # Snap Graph View directly above Inspection & Setup so they open grouped
            self.graph_win.adjustSize()
            gx = self.x()
            gy = self.y() - self.graph_win.height() + 2
            self._syncing_pos = True
            try:
                setattr(self.graph_win, "_syncing_pos", True)
                self.graph_win.move(gx, gy)
            finally:
                setattr(self.graph_win, "_syncing_pos", False)
                self._syncing_pos = False
            self.graph_win.show()
            self.graph_win.raise_()
            self.graph_win.activateWindow()

    def moveEvent(self, event: G.QMoveEvent) -> None:
        super().moveEvent(event)
        if getattr(self, "_syncing_pos", False):
            return
        if self.graph_win is not None and self.graph_win.isVisible():
            self._syncing_pos = True
            try:
                setattr(self.graph_win, "_syncing_pos", True)
                self.graph_win.move(self.x(), self.y() - self.graph_win.height() + 2)
            finally:
                setattr(self.graph_win, "_syncing_pos", False)
                self._syncing_pos = False

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton:
            if W.QApplication.platformName() == "wayland":
                wh = self.windowHandle()
                if wh and wh.startSystemMove():
                    return
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if self._drag_pos is not None and event.buttons() & C.Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event: G.QMouseEvent) -> None:
        self._drag_pos = None
