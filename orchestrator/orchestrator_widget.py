#!/usr/bin/env python3
"""PySide6 floating Orchestrator Widget for OpenCode Fleet v2 (runs on ASUS controller).

Features:
  - 3-way Master Model Toggle: DeepSeek DGX | NVIDIA Nemotron | OpenAI GPT
    (saved immediately to ~/.config/fleet-v2/fleet_state.json for OpenCode MCP)
  - Master Status Card (live OpenCode DB tok/s, requests, tokens + OpenAI Codex 5h/weekly limits)
  - All 7 ZeroTier Devices grid:
      • Online/offline status & current user/task
      • Usage toggle checkbox (live feed to fleet_execute_task)
      • Remote Start / Stop Ollama + Model Switch dropdown
      • Orchestrator-control lock indicator
      • CPU / GPU / VRAM / RAM bars
  - Active Workflow strip (PLAN / EXECUTE / ANALYZE + checklist progress)
"""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.app_launcher import ensure_domain_app, probe_all_domains
from orchestrator.fleet_client import FleetClient, codex_limits, opencode_active_context
from orchestrator.state import FleetStateStore, load_json_safe
from orchestrator.topology_graph import TopologyGraphWidget

ORCH_STYLE = """
QWidget { color: #E2E8F0; font-family: Ubuntu Sans, Sans-Serif; font-size: 12px; }
QFrame#surface { background: #0E141B; border: 1px solid #223042; border-radius: 15px; }
QFrame#card { background: #16202C; border: 1px solid #243345; border-radius: 10px; }
QFrame#nodeCard { background: #151E29; border: 1px solid #223042; border-radius: 9px; }
QLabel { background: transparent; border: 0; }
QLabel#title { font-size: 13px; font-weight: 700; color: #F8FAFC; }
QLabel#section { font-size: 10px; font-weight: 700; color: #94A3B8; letter-spacing: 0.6px; }
QLabel#muted { color: #94A3B8; font-size: 10.5px; }
QComboBox { background: #0F172A; border: 1px solid #334155; border-radius: 6px; padding: 4px 8px; font-size: 11.5px; color: #F1F5F9; min-height: 22px; }
QComboBox:hover { border-color: #60A5FA; }
QComboBox::drop-down { border: 0; width: 20px; }
QComboBox QAbstractItemView { background-color: rgba(15, 23, 42, 232); border: 1px solid #475569; border-radius: 6px; padding: 4px; color: #F8FAFC; font-size: 12px; outline: 0; selection-background-color: #2563EB; selection-color: #FFFFFF; }
QComboBox QAbstractItemView::item { padding: 6px 10px; min-height: 24px; color: #F8FAFC; background: transparent; border-radius: 4px; }
QComboBox QAbstractItemView::item:hover { background-color: rgba(59, 130, 246, 150); color: #FFFFFF; }
QComboBox QAbstractItemView::item:selected { background-color: #2563EB; color: #FFFFFF; }
QProgressBar { background: #0F172A; border: 0; border-radius: 2px; height: 5px; }
QPushButton { background: #1E293B; border: 1px solid #334155; border-radius: 6px; padding: 4px 8px; font-size: 11px; font-weight: 600; color: #E2E8F0; }
QPushButton:hover { background: #273549; }
QPushButton:disabled { background: #111827; color: #475569; border-color: #1E293B; }
QPushButton#masterBtn { background: #141D28; border: 1px solid #2B3B4E; padding: 5px 8px; border-radius: 7px; }
QPushButton#masterBtn:checked { background: #1D4ED8; border-color: #60A5FA; color: #FFFFFF; }
QPushButton#startBtn { background: #14532D; border-color: #16A34A; color: #DCFCE7; padding: 3px 7px; }
QPushButton#startBtn:hover { background: #166534; border-color: #22C55E; color: #FFFFFF; }
QPushButton#startBtn:pressed { background: #052E16; }
QPushButton#startBtn:disabled { background: #111827; border-color: #1E293B; color: #475569; }
QPushButton#stopBtn { background: #7F1D1D; border-color: #DC2626; color: #FEE2E2; padding: 3px 7px; }
QPushButton#stopBtn:hover { background: #991B1B; border-color: #EF4444; color: #FFFFFF; }
QPushButton#stopBtn:pressed { background: #450A0A; }
QPushButton#stopBtn:disabled { background: #111827; border-color: #1E293B; color: #475569; }
QPushButton#loadBtn { background: #312E81; border-color: #6366F1; color: #E0E7FF; padding: 3px 6px; font-size: 10px; }
QPushButton#loadBtn:hover { background: #3730A3; border-color: #818CF8; color: #FFFFFF; }
QPushButton#loadBtn:pressed { background: #1E1B4B; }
QPushButton#loadBtn:disabled { background: #111827; border-color: #1E293B; color: #475569; }
QPushButton#unloadBtn { background: #78350F; border-color: #D97706; color: #FEF3C7; padding: 3px 6px; font-size: 10px; }
QPushButton#unloadBtn:hover { background: #92400E; border-color: #F59E0B; color: #FFFFFF; }
QPushButton#unloadBtn:pressed { background: #451A03; }
QPushButton#unloadBtn:disabled { background: #111827; border-color: #1E293B; color: #475569; }
QPushButton#headerBtn { background: transparent; border: 0; color: #94A3B8; font-size: 13px; padding: 2px 6px; }
QPushButton#headerBtn:hover { color: #F8FAFC; background: #1E293B; }
"""


class ActivityBar(W.QWidget):
    """Smooth animated loading/activity bar (matches previous v1 ActivityProgressBar)."""

    def __init__(self, accent: str = "#38BDF8", height: int = 5, parent=None):
        super().__init__(parent)
        self._accent = G.QColor(accent)
        self._sweep_color = G.QColor("#F59E0B")
        self._mode = "idle"  # "idle" | "active" | "loading" | "offline"
        self._value = 0.0
        self._phase = 0.0
        self.setFixedHeight(height)

        self._anim = C.QTimer(self)
        self._anim.setInterval(33)  # ~30 FPS
        self._anim.timeout.connect(self._tick)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.032) % 1.0
        self.update()

    def set_activity(
        self,
        mode: str,
        value: float = 0.0,
        accent: str | None = None,
        tooltip: str = "",
        sweep_color: str | None = None,
    ) -> None:
        if accent:
            self._accent = G.QColor(accent)
        if sweep_color:
            self._sweep_color = G.QColor(sweep_color)
        self._mode = mode
        self._value = max(0.0, min(100.0, float(value)))
        if tooltip:
            self.setToolTip(tooltip)
        if mode in ("active", "loading"):
            if not self._anim.isActive():
                self._anim.start()
        else:
            if self._anim.isActive():
                self._anim.stop()
        self.update()

    def paintEvent(self, event) -> None:
        painter = G.QPainter(self)
        painter.setRenderHint(G.QPainter.Antialiasing)
        rect = C.QRectF(self.rect())
        w = rect.width()
        h = rect.height()
        radius = h / 2.0

        # Track
        painter.setPen(C.Qt.NoPen)
        painter.setBrush(G.QColor("#0F172A"))
        painter.drawRoundedRect(rect, radius, radius)

        if self._mode == "offline":
            painter.setBrush(G.QColor(239, 68, 68, 95))
            painter.drawRoundedRect(rect, radius, radius)
        elif self._mode == "loading":
            bar_w = max(40.0, w * 0.36)
            pos = self._phase * (w + bar_w) - bar_w
            grad = G.QLinearGradient(pos, 0, pos + bar_w, 0)
            c_edge = G.QColor(self._sweep_color)
            c_edge.setAlpha(25)
            c_mid = G.QColor(self._sweep_color)
            c_mid.setAlpha(250)
            grad.setColorAt(0.0, c_edge)
            grad.setColorAt(0.5, c_mid)
            grad.setColorAt(1.0, c_edge)
            painter.setClipRect(rect)
            painter.setBrush(grad)
            painter.drawRoundedRect(C.QRectF(pos, 0, bar_w, h), radius, radius)
        elif self._mode == "active":
            if self._value >= 5.0:
                fill_w = max(14.0, w * (self._value / 100.0))
                painter.setBrush(self._accent)
                painter.drawRoundedRect(C.QRectF(0, 0, fill_w, h), radius, radius)
                shimmer_w = max(20.0, fill_w * 0.35)
                pos = self._phase * (fill_w + shimmer_w) - shimmer_w
                grad = G.QLinearGradient(pos, 0, pos + shimmer_w, 0)
                grad.setColorAt(0.0, G.QColor(255, 255, 255, 0))
                grad.setColorAt(0.5, G.QColor(255, 255, 255, 130))
                grad.setColorAt(1.0, G.QColor(255, 255, 255, 0))
                painter.setClipRect(C.QRectF(0, 0, fill_w, h))
                painter.setBrush(grad)
                painter.drawRoundedRect(C.QRectF(pos, 0, shimmer_w, h), radius, radius)
            else:
                bar_w = max(40.0, w * 0.38)
                pos = self._phase * (w + bar_w) - bar_w
                grad = G.QLinearGradient(pos, 0, pos + bar_w, 0)
                c_edge = G.QColor(self._accent)
                c_edge.setAlpha(30)
                c_mid = G.QColor(self._accent)
                c_mid.setAlpha(245)
                grad.setColorAt(0.0, c_edge)
                grad.setColorAt(0.5, c_mid)
                grad.setColorAt(1.0, c_edge)
                painter.setClipRect(rect)
                painter.setBrush(grad)
                painter.drawRoundedRect(C.QRectF(pos, 0, bar_w, h), radius, radius)
        elif self._value > 0.0:
            fill_w = max(6.0, w * (self._value / 100.0))
            muted = G.QColor(self._accent)
            muted.setAlpha(110)
            painter.setBrush(muted)
            painter.drawRoundedRect(C.QRectF(0, 0, fill_w, h), radius, radius)

        painter.end()


class NodeRowWidget(W.QFrame):
    """One compact card per ZeroTier device inside the Orchestrator Widget."""

    def __init__(self, node_id: str, controller: "OrchestratorWidget", parent=None):
        super().__init__(parent)
        self.node_id = node_id
        self.ctrl = controller
        self._last_models: list[str] = []
        self._last_loaded: str = ""
        self.setObjectName("nodeCard")

        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(9, 7, 9, 7)
        layout.setSpacing(4)

        # Row 1: Checkbox + Dot + Name + Status Badge + Start/Stop
        r1 = W.QHBoxLayout()
        r1.setSpacing(6)
        self.use_check = W.QCheckBox()
        self.use_check.setToolTip("Include this node in OpenCode MCP task routing")
        self.use_check.toggled.connect(lambda on: self.ctrl.on_toggle_node(self.node_id, on))
        r1.addWidget(self.use_check)

        self.dot = W.QLabel("●")
        r1.addWidget(self.dot)
        self.name_lbl = W.QLabel(node_id)
        self.name_lbl.setStyleSheet("font-weight: 700; color: #F1F5F9;")
        r1.addWidget(self.name_lbl)

        self.badge = W.QLabel("Offline")
        self.badge.setStyleSheet("background: #334155; color: #CBD5E1; border-radius: 4px; padding: 1px 5px; font-size: 9.5px; font-weight: 700;")
        r1.addWidget(self.badge)
        r1.addStretch(1)

        self.refresh_btn = W.QPushButton("↻")
        self.refresh_btn.setFixedWidth(24)
        self.refresh_btn.setToolTip("Refresh this node")
        self.refresh_btn.setStyleSheet("padding: 3px 4px; font-size: 12px;")
        self.refresh_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "refresh"))
        r1.addWidget(self.refresh_btn)

        self.probe_btn = W.QPushButton("Probe")
        self.probe_btn.setToolTip("Probe node_agent & Ollama connectivity, RTT, and loaded model")
        self.probe_btn.setStyleSheet("padding: 3px 6px; font-size: 9.5px; background: #1E293B; border: 1px solid #334155;")
        self.probe_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "probe"))
        r1.addWidget(self.probe_btn)

        self.start_btn = W.QPushButton("Start")
        self.start_btn.setObjectName("startBtn")
        self.start_btn.setToolTip("Start ollama.service (without loading a model)")
        self.start_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "start"))
        r1.addWidget(self.start_btn)

        self.stop_btn = W.QPushButton("Stop")
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setToolTip("Stop ollama.service")
        self.stop_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "stop"))
        r1.addWidget(self.stop_btn)
        layout.addLayout(r1)

        # Row 2: IP + current user + model dropdown + Load/Unload
        r2 = W.QHBoxLayout()
        r2.setSpacing(4)
        self.meta_lbl = W.QLabel("")
        self.meta_lbl.setObjectName("muted")
        r2.addWidget(self.meta_lbl, 1)

        self.model_combo = W.QComboBox()
        self.model_combo.setMinimumWidth(140)
        self.model_combo.view().setMinimumWidth(240)
        self.model_combo.view().window().setWindowOpacity(0.94)
        self.model_combo.setToolTip("Select an Ollama model, then click Load or Unload")
        r2.addWidget(self.model_combo)

        self.load_btn = W.QPushButton("Load")
        self.load_btn.setObjectName("loadBtn")
        self.load_btn.setToolTip("Load selected Ollama model into memory")
        self.load_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "switch_model", self.model_combo.currentText().strip()))
        r2.addWidget(self.load_btn)

        self.unload_btn = W.QPushButton("Unload")
        self.unload_btn.setObjectName("unloadBtn")
        self.unload_btn.setToolTip("Unload selected Ollama model from memory (keeps service running)")
        self.unload_btn.clicked.connect(lambda: self.ctrl.on_node_action(self.node_id, "unload_model", self.model_combo.currentText().strip()))
        r2.addWidget(self.unload_btn)
        layout.addLayout(r2)

        # Row 3: Ollama service + loaded model status + CPU / GPU / RAM metrics
        self.svc_status_lbl = W.QLabel("Ollama: — · No model loaded")
        self.svc_status_lbl.setStyleSheet("color: #CBD5E1; font-size: 10px; font-weight: 600;")
        layout.addWidget(self.svc_status_lbl)

        self.stats_lbl = W.QLabel("CPU: — · GPU: — · RAM: —")
        self.stats_lbl.setObjectName("muted")
        layout.addWidget(self.stats_lbl)

        # Row 4: Animated activity / loading bar
        self.activity_bar = ActivityBar(accent="#22C55E", height=5)
        layout.addWidget(self.activity_bar)

    def set_pending(self, action: str, label: str = "Working…") -> None:
        colors = {
            "refresh": "#38BDF8",       # sky blue
            "probe": "#22C55E",         # emerald green
            "start": "#22C55E",         # emerald green
            "stop": "#EF4444",          # rose red
            "switch_model": "#A78BFA",  # violet purple
            "unload_model": "#F59E0B",  # amber
        }
        self._pending_until = time.monotonic() + 1.25
        self._pending_color = colors.get(action, "#F59E0B")
        self._pending_label = label
        self.activity_bar.set_activity("loading", 0.0, tooltip=label, sweep_color=self._pending_color)

    def clear_pending_if_done(self) -> bool:
        until = getattr(self, "_pending_until", 0.0)
        if time.monotonic() < until:
            self.activity_bar.set_activity(
                "loading",
                0.0,
                tooltip=getattr(self, "_pending_label", "Working…"),
                sweep_color=getattr(self, "_pending_color", "#F59E0B"),
            )
            return True
        return False

    def update_data(self, n: dict[str, Any]) -> None:
        self.name_lbl.setText(n.get("name", self.node_id))
        online = bool(n.get("online"))
        enabled = bool(n.get("enabled_by_user"))
        locked = online and n.get("agent_online") and not n.get("orchestrator_control_enabled")
        ollama_state = n.get("ollama_status", "offline")

        if self.use_check.isChecked() != enabled:
            self.use_check.blockSignals(True)
            self.use_check.setChecked(enabled)
            self.use_check.blockSignals(False)

        self.dot.setStyleSheet(f"color: {'#22C55E' if online else '#64748B'};")

        if not online:
            self.badge.setText("NotAvailable")
            self.badge.setStyleSheet("background: #7F1D1D; color: #FEE2E2; border-radius: 4px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;")
        elif not enabled or locked:
            self.badge.setText("NotEnabled")
            self.badge.setStyleSheet("background: #334155; color: #CBD5E1; border-radius: 4px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;")
        elif ollama_state != "active":
            self.badge.setText("ON-(invoked)")
            self.badge.setStyleSheet("background: #1E3A5F; color: #BFDBFE; border-radius: 4px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;")
        elif n.get("loaded_models") and n.get("current_user"):
            self.badge.setText("ON-(running)")
            self.badge.setStyleSheet("background: #14532D; color: #86EFAC; border-radius: 4px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;")
        else:
            self.badge.setText("ON-(idle)")
            self.badge.setStyleSheet("background: #0F3E46; color: #67E8F9; border-radius: 4px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;")

        can_service = online and bool(n.get("agent_online")) and not locked
        can_model = online and not locked and (bool(n.get("agent_online")) or ollama_state == "active")
        self.start_btn.setEnabled(can_service)
        self.stop_btn.setEnabled(can_service)
        self.model_combo.setEnabled(can_model)
        self.load_btn.setEnabled(can_model and bool(n.get("installed_models")))
        self.unload_btn.setEnabled(can_model and bool(n.get("loaded_models")))
        self.start_btn.setToolTip("Start ollama.service" if can_service else "Requires node_agent online & unlocked")
        self.stop_btn.setToolTip("Stop ollama.service" if can_service else "Requires node_agent online & unlocked")

        ip_txt = n.get("ip") or "no IP"
        user = n.get("current_user") or ("idle" if online else "unreachable")
        self.meta_lbl.setText(f"{ip_txt} · {user}")

        installed = n.get("installed_models") or []
        loaded = n.get("loaded_models") or []
        loaded_name = loaded[0] if loaded else ""
        svc_txt = "RUNNING" if ollama_state == "active" else ("OFFLINE" if not online else "STOPPED")
        mdl_txt = f"Loaded: {loaded_name}" if loaded_name else "No model loaded"
        self.svc_status_lbl.setText(f"Ollama: {svc_txt} · {mdl_txt}")

        if installed and installed != self._last_models:
            self.model_combo.blockSignals(True)
            self.model_combo.clear()
            self.model_combo.addItems(installed)
            if loaded_name and loaded_name in installed:
                self.model_combo.setCurrentText(loaded_name)
            self.model_combo.blockSignals(False)
            self._last_models = list(installed)
            self._last_loaded = loaded_name
        elif loaded_name != self._last_loaded and not self.model_combo.view().isVisible():
            if loaded_name and loaded_name in installed:
                self.model_combo.blockSignals(True)
                self.model_combo.setCurrentText(loaded_name)
                self.model_combo.blockSignals(False)
            self._last_loaded = loaded_name
        elif not installed and not self._last_models:
            self.model_combo.setPlaceholderText("no models")

        m = n.get("metrics") or {}
        if m:
            cpu = m.get("cpu_percent", 0.0)
            ram = m.get("ram") or {}
            gpu = m.get("gpu") or {}
            gpu_pct = float(gpu.get("util_percent", 0.0)) if gpu.get("available") else 0.0
            gpu_txt = f"{gpu_pct:.0f}% ({gpu.get('vram_used_gb', 0):.1f}/{gpu.get('vram_total_gb', 0):.1f}G)" if gpu.get("available") else "CPU"
            tok_s = float(n.get("tok_s") or 0.0)
            tok_part = f" · {tok_s:.1f} tok/s" if tok_s > 0 else ""
            self.stats_lbl.setText(f"CPU: {cpu:.0f}% · GPU: {gpu_txt} · RAM: {ram.get('used_gb', 0):.1f}/{ram.get('total_gb', 0):.1f} GB{tok_part}")
            load_pct = max(gpu_pct, float(cpu))
            if self.clear_pending_if_done():
                return
            if not online:
                self.activity_bar.set_activity("offline", 0.0, tooltip="Offline")
            elif n.get("pending"):
                self.activity_bar.set_activity("loading", 0.0, tooltip=str(n.get("pending")))
            elif not enabled:
                self.activity_bar.set_activity("idle", 0.0, "#475569", tooltip="Excluded")
            elif locked:
                self.activity_bar.set_activity("idle", load_pct, "#F59E0B", tooltip="Locked by node owner")
            elif n.get("current_user") or (ollama_state == "active" and load_pct >= 25.0):
                self.activity_bar.set_activity("active", load_pct, "#22C55E", tooltip=f"Active · {load_pct:.0f}%")
            elif ollama_state == "active":
                self.activity_bar.set_activity("idle", min(load_pct, 35.0), "#38BDF8", tooltip="Ready / idle")
            else:
                self.activity_bar.set_activity("idle", 0.0, "#64748B", tooltip="Stopped")
        else:
            self.stats_lbl.setText(n.get("error") or "CPU: — · GPU: — · RAM: —")
            if self.clear_pending_if_done():
                return
            if not online:
                self.activity_bar.set_activity("offline", 0.0, tooltip="Offline")
            elif n.get("pending"):
                self.activity_bar.set_activity("loading", 0.0, tooltip=str(n.get("pending")))
            else:
                self.activity_bar.set_activity("idle", 0.0, "#64748B")


class OrchestratorWidget(W.QWidget):
    _snapshot_ready = C.Signal(dict)
    _feedback_ready = C.Signal(str, bool)
    _probe_result_ready = C.Signal(str, bool, str)
    _node_probe_visual = C.Signal(str, str, str)

    def __init__(self, client: FleetClient | None = None, parent=None, show_tray: bool = True):
        super().__init__(parent)
        self.client = client or FleetClient()
        self._drag_pos: C.QPoint | None = None
        self._node_rows: dict[str, NodeRowWidget] = {}
        self._last_codex_at = 0.0
        self._codex_cache: dict[str, Any] = {}
        self._show_offline = False
        self._graph_expanded = False
        self._base_width = 464
        self._expanded_width = 708
        # Sync persisted GUI domains with actual running apps on startup so closed apps reset to OFF after reboot
        try:
            saved_domains = self.client.store.read().get("enabled_domains") or {}
            probed = probe_all_domains(saved_domains)
            for d in probed:
                did = d.get("id")
                if did in ("cad", "blender", "pcb") and saved_domains.get(did) and not d.get("app_running"):
                    self.client.store.set_domain(did, False)
        except Exception:
            pass

        self.setWindowTitle("OpenCode Fleet v2 — Orchestrator")
        self.setWindowFlags(C.Qt.FramelessWindowHint | C.Qt.WindowStaysOnTopHint | C.Qt.Window)
        self.setAttribute(C.Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(self._base_width)
        self.setStyleSheet(ORCH_STYLE)
        self._tray = self._setup_tray() if show_tray else None

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        surface = W.QFrame()
        surface.setObjectName("surface")
        outer.addWidget(surface)

        main_col = W.QVBoxLayout(surface)
        main_col.setContentsMargins(12, 10, 12, 12)
        main_col.setSpacing(8)

        left_container = W.QWidget()
        layout = W.QVBoxLayout(left_container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        main_col.addWidget(left_container)

        # Header
        header = W.QHBoxLayout()
        title = W.QLabel("Fleet v2 Orchestrator")
        title.setObjectName("title")
        header.addWidget(title)
        self.mode_badge = W.QLabel("PLAN")
        self.mode_badge.setStyleSheet("background: #1E3A8A; color: #BFDBFE; border-radius: 5px; padding: 2px 7px; font-size: 10px; font-weight: 700;")
        header.addWidget(self.mode_badge)
        header.addStretch(1)
        self.abort_btn = W.QPushButton("Stop Run")
        self.abort_btn.setToolTip("Terminate active workflow, kill stuck MCP workers, and release all claimed nodes")
        self.abort_btn.setStyleSheet(
            "QPushButton { background: #7F1D1D; border: 1px solid #B91C1C; color: #FEE2E2; border-radius: 5px; font-size: 9.5px; font-weight: 700; padding: 2px 7px; }"
            "QPushButton:hover { background: #991B1B; border-color: #EF4444; }"
            "QPushButton:pressed { background: #450A0A; }"
            "QPushButton:disabled { background: #1E293B; border-color: #334155; color: #64748B; }"
        )
        self.abort_btn.clicked.connect(self._on_abort_workflow)
        header.addWidget(self.abort_btn)
        self.graph_btn = W.QPushButton("Graph ▾")
        self.graph_btn.setCheckable(True)
        self.graph_btn.setChecked(False)
        self.graph_btn.setToolTip("Expand/collapse live graphical topology viewer below header")
        self.graph_btn.setStyleSheet("background: #1E293B; border: 1px solid #334155; color: #CBD5E1; border-radius: 5px; font-size: 9.5px; font-weight: 700; padding: 2px 7px;")
        self.graph_btn.clicked.connect(self._on_toggle_graph)
        header.addWidget(self.graph_btn)
        self.pin_btn = W.QPushButton("Top")
        self.pin_btn.setObjectName("headerBtn")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(True)
        self.pin_btn.setToolTip("Toggle Always on Top")
        self.pin_btn.clicked.connect(self._on_toggle_pin)
        self._style_pin_btn(True)
        header.addWidget(self.pin_btn)
        min_btn = W.QPushButton("−")
        min_btn.setObjectName("headerBtn")
        min_btn.clicked.connect(self.showMinimized)
        header.addWidget(min_btn)
        close_btn = W.QPushButton("×")
        close_btn.setObjectName("headerBtn")
        close_btn.setToolTip("Hide to system tray (use tray icon → Quit to exit)")
        close_btn.clicked.connect(self.hide)
        header.addWidget(close_btn)
        layout.addLayout(header)

        # Collapsible Graphical Topology Panel directly below the header bar
        self.topology_graph = TopologyGraphWidget()
        self.topology_graph.hide()
        layout.addWidget(self.topology_graph)

        # Master Selector Card
        mcard = W.QFrame()
        mcard.setObjectName("card")
        ml = W.QVBoxLayout(mcard)
        ml.setContentsMargins(10, 8, 10, 8)
        ml.setSpacing(6)

        mrow = W.QHBoxLayout()
        msec = W.QLabel("MASTER MODEL (SYNCED TO OPENCODE MCP)")
        msec.setObjectName("section")
        mrow.addWidget(msec)
        mrow.addStretch(1)
        ml.addLayout(mrow)

        toggle_row = W.QHBoxLayout()
        toggle_row.setSpacing(5)
        self.master_group = W.QButtonGroup(self)
        self.master_group.setExclusive(True)
        self.master_btns: dict[str, W.QPushButton] = {}
        for mid, label in (("deepseek", "DeepSeek DGX"), ("nemotron", "Nemotron"), ("openai", "OpenAI GPT")):
            b = W.QPushButton(label)
            b.setObjectName("masterBtn")
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, key=mid: self.on_select_master(key))
            self.master_group.addButton(b)
            toggle_row.addWidget(b, 1)
            self.master_btns[mid] = b
        ml.addLayout(toggle_row)

        # Compact live stats row for ALL 3 Masters simultaneously
        self.master_rows: dict[str, tuple[W.QFrame, W.QLabel, W.QLabel, W.QLabel, ActivityBar]] = {}
        for mid, label, accent in (
            ("deepseek", "DeepSeek", "#38BDF8"),
            ("nemotron", "Nemotron", "#91CF42"),
            ("openai", "OpenAI", "#A78BFA"),
        ):
            rf = W.QFrame()
            rf.setStyleSheet("QFrame { background: #111822; border: 1px solid #1E293B; border-radius: 6px; }")
            rl = W.QVBoxLayout(rf)
            rl.setContentsMargins(7, 4, 7, 4)
            rl.setSpacing(2)
            top = W.QHBoxLayout()
            top.setSpacing(5)
            dot = W.QLabel("●")
            dot.setStyleSheet(f"color: {accent}; font-size: 9px;")
            name_lbl = W.QLabel(label)
            name_lbl.setStyleSheet("font-weight: 700; font-size: 10.5px; color: #E2E8F0;")
            stat_lbl = W.QLabel("— tok/s · 0 req · 0 tok")
            stat_lbl.setObjectName("muted")
            stat_lbl.setAlignment(C.Qt.AlignRight | C.Qt.AlignVCenter)
            r_btn = W.QPushButton("↻")
            r_btn.setFixedWidth(22)
            r_btn.setToolTip(f"Refresh {label} live stats & limits")
            r_btn.setStyleSheet("padding: 1px 3px; font-size: 11px;")
            r_btn.clicked.connect(lambda _=False, key=mid: self.on_refresh_single_master(key))
            p_btn = W.QPushButton("Probe")
            p_btn.setToolTip(f"Probe {label} endpoint connectivity & RTT latency")
            p_btn.setStyleSheet("padding: 1px 6px; font-size: 9.5px; background: #1E293B; border: 1px solid #334155;")
            p_btn.clicked.connect(lambda _=False, key=mid: self.on_probe_master(key))
            top.addWidget(dot)
            top.addWidget(name_lbl)
            top.addStretch(1)
            top.addWidget(stat_lbl)
            top.addWidget(r_btn)
            top.addWidget(p_btn)
            rl.addLayout(top)
            bar = ActivityBar(accent=accent, height=4)
            rl.addWidget(bar)
            ml.addWidget(rf)
            self.master_rows[mid] = (rf, dot, name_lbl, stat_lbl, bar)

        self.workflow_lbl = W.QLabel("Checklist: no active plan")
        self.workflow_lbl.setObjectName("muted")
        ml.addWidget(self.workflow_lbl)
        layout.addWidget(mcard)

        # Work Types / Application MCP Selector Card
        dcard = W.QFrame()
        dcard.setObjectName("card")
        dl = W.QVBoxLayout(dcard)
        dl.setContentsMargins(10, 7, 10, 7)
        dl.setSpacing(5)
        dsec = W.QLabel("WORK TYPES (ACTIVE MCP SERVERS)")
        dsec.setObjectName("section")
        dl.addWidget(dsec)
        drow = W.QHBoxLayout()
        drow.setSpacing(5)
        self.domain_btns: dict[str, W.QPushButton] = {}
        for did, dlabel in (("coding", "Coding"), ("cad", "CAD"), ("blender", "Blender"), ("pcb", "PCB")):
            btn = W.QPushButton(f"● {dlabel}")
            btn.setCheckable(True)
            btn.setChecked(did == "coding")
            btn.setToolTip(f"Toggle {dlabel} workflow & MCP")
            btn.clicked.connect(lambda checked, key=did: self._on_toggle_domain(key, checked))
            self.domain_btns[did] = btn
            drow.addWidget(btn)
        dl.addLayout(drow)
        layout.addWidget(dcard)

        # Feedback line
        self.feedback_lbl = W.QLabel("")
        self.feedback_lbl.setStyleSheet("color: #93C5FD; font-size: 10.5px;")
        self.feedback_lbl.hide()
        layout.addWidget(self.feedback_lbl)

        # ZeroTier Devices section
        nsec = W.QLabel("ZEROTIER NODES (CHECKBOX = INCLUDE IN ORCHESTRATION)")
        nsec.setObjectName("section")
        layout.addWidget(nsec)

        self.nodes_box = W.QVBoxLayout()
        self.nodes_box.setSpacing(5)
        layout.addLayout(self.nodes_box)

        # Collapsible Offline Nodes dropdown toggle
        self.offline_toggle_btn = W.QPushButton("Offline Nodes (0)  ▸")
        self.offline_toggle_btn.setCheckable(True)
        self.offline_toggle_btn.setChecked(False)
        self.offline_toggle_btn.setStyleSheet(
            "QPushButton { background: #121923; border: 1px solid #243345; border-radius: 6px; "
            "color: #94A3B8; font-size: 10.5px; font-weight: 700; padding: 4px 8px; text-align: left; }"
            "QPushButton:hover { background: #182230; color: #E2E8F0; border-color: #3B82F6; }"
        )
        self.offline_toggle_btn.clicked.connect(self._on_toggle_offline)
        layout.addWidget(self.offline_toggle_btn)

        self.offline_container = W.QWidget()
        self.offline_box = W.QVBoxLayout(self.offline_container)
        self.offline_box.setContentsMargins(0, 0, 0, 0)
        self.offline_box.setSpacing(5)
        self.offline_container.hide()
        layout.addWidget(self.offline_container)

        self._snapshot_ready.connect(self.apply_snapshot)
        self._feedback_ready.connect(self._show_feedback)
        self._probe_result_ready.connect(self._show_probe_popup)
        self._node_probe_visual.connect(self.topology_graph.set_node_probe_state)

        self._timer = C.QTimer(self)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self.poll_async)
        self._timer.start()
        self.poll_async()

    def _setup_tray(self) -> W.QSystemTrayIcon | None:
        if not W.QSystemTrayIcon.isSystemTrayAvailable():
            return None
        pix = G.QPixmap(160, 48)
        pix.fill(C.Qt.transparent)
        p = G.QPainter(pix)
        p.setRenderHint(G.QPainter.Antialiasing)
        p.setBrush(G.QColor("#0E141B"))
        p.setPen(G.QPen(G.QColor("#38BDF8"), 4))
        p.drawRoundedRect(3, 3, 154, 42, 12, 12)
        p.setPen(C.Qt.NoPen)
        p.setBrush(G.QColor("#38BDF8"))
        p.drawEllipse(13, 17, 14, 14)
        p.setPen(G.QColor("#F8FAFC"))
        f = p.font(); f.setPixelSize(20); f.setBold(True); p.setFont(f)
        p.drawText(C.QRectF(30, 3, 124, 42), C.Qt.AlignCenter, "Fleet-Control")
        p.end()

        tray = W.QSystemTrayIcon(G.QIcon(pix), self)
        tray.setToolTip("Fleet-Control (Orchestrator)")
        menu = W.QMenu()
        act_show = menu.addAction("Show")
        act_show.triggered.connect(lambda: (self.showNormal(), self.raise_(), self.activateWindow()))
        act_ref = menu.addAction("Refresh")
        act_ref.triggered.connect(self.on_refresh_master)
        self._tray_pin_act = menu.addAction("Always on Top")
        self._tray_pin_act.setCheckable(True)
        self._tray_pin_act.setChecked(True)
        self._tray_pin_act.triggered.connect(lambda checked: (self.pin_btn.setChecked(checked), self._on_toggle_pin()))
        menu.addSeparator()
        act_quit = menu.addAction("Quit")
        act_quit.triggered.connect(W.QApplication.quit)
        tray.setContextMenu(menu)
        tray.activated.connect(lambda reason: (self.hide() if self.isVisible() else (self.showNormal(), self.raise_(), self.activateWindow())) if reason == W.QSystemTrayIcon.Trigger else None)
        tray.show()
        return tray

    def _style_domain_btn(self, btn: W.QPushButton, label: str, enabled: bool, status: str, app_running: bool = False) -> None:
        # Exact color contract:
        #   Green  = MCP online & ready
        #   Yellow = Application is open, MCP not online yet
        #   Red    = Enabled but MCP disconnected / app closed
        #   Gray   = Disabled & app closed
        btn.setText(f"● {label}")
        if status == "ready" and enabled:
            fg, border, bg, fw = "#22C55E", "#22C55E", "#13281A", "700"
        elif app_running and status in ("starting", "no_socket", "stopped"):
            fg, border, bg, fw = "#FACC15", "#EAB308", "#2A2310", "700"
        elif enabled:
            # Enabled while disconnected/closed/missing -> Red
            fg, border, bg, fw = "#EF4444", "#DC2626", "#2A161A", "700"
        else:
            fg, border, bg, fw = "#94A3B8", "#243345", "#111822", "600"
        btn.setStyleSheet(
            f"QPushButton {{ background: {bg}; border: 1px solid {border}; color: {fg}; border-radius: 6px; padding: 3px 6px; font-size: 10.5px; font-weight: {fw}; }}"
            f"QPushButton:hover {{ border-color: #93C5FD; }}"
        )

    def _on_toggle_domain(self, domain_id: str, checked: bool) -> None:
        def _work():
            try:
                self.client.store.set_domain(domain_id, checked)
            except Exception as exc:
                self._feedback_ready.emit(f"Domain error: {exc}", False)
                return
            if checked and domain_id != "coding":
                res = ensure_domain_app(domain_id)
                if res.get("ok"):
                    msg = res.get("detail") or f"{domain_id.upper()} enabled"
                    self._feedback_ready.emit(msg, True)
                else:
                    self._feedback_ready.emit(f"{domain_id.upper()}: {res.get('error', 'launch failed')}", False)
            elif not checked and domain_id != "coding":
                self._feedback_ready.emit(f"{domain_id.upper()} disabled (app left open safely)", True)
            else:
                self._feedback_ready.emit(f"Coding {'enabled' if checked else 'disabled'}", True)
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def _on_toggle_offline(self) -> None:
        self._show_offline = self.offline_toggle_btn.isChecked()
        self.offline_container.setVisible(self._show_offline)
        count = self.offline_box.count()
        arrow = "▾" if self._show_offline else "▸"
        self.offline_toggle_btn.setText(f"Offline Nodes ({count})  {arrow}")
        self.adjustSize()

    def _on_abort_workflow(self) -> None:
        self.abort_btn.setEnabled(False)
        self.abort_btn.setText("Stopping…")

        def _work():
            released = 0
            flag_path = Path.home() / ".config" / "fleet-v2" / "abort.flag"
            try:
                flag_path.parent.mkdir(parents=True, exist_ok=True)
                flag_path.write_text(str(time.time()), encoding="utf-8")
            except Exception:
                pass
            # Kill active/orphaned MCP worker processes so in-flight HTTP calls to Ollama drop immediately
            try:
                subprocess.run(["pkill", "-TERM", "-f", "mcp_server/server.py"], capture_output=True, timeout=3)
            except Exception:
                pass
            # Release every online node claim
            try:
                for n in self.client.get_all_nodes(timeout=1.5):
                    if n.get("online") and n.get("agent_online"):
                        try:
                            self.client.node_action(str(n["id"]), "release")
                            released += 1
                        except Exception:
                            pass
            except Exception:
                pass
            # Mark any 'running' tasks in active plan as 'aborted'
            try:
                st = self.client.store.read()
                pp = st.get("active_plan_path")
                if pp and Path(pp).is_file():
                    from mcp_server.planner import PlanStore
                    ps = PlanStore(Path(pp).parent.parent)
                    plan = ps.load_plan()
                    for t in plan.get("tasks", []):
                        if t.get("status") == "running":
                            ps.update_task(str(t["id"]), status="aborted", last_error="Terminated from Orchestrator UI")
            except Exception:
                pass
            try:
                self.client.store.set_mode("plan")
            except Exception:
                pass
            # Clear abort flag after short grace window so the next run starts clean
            time.sleep(0.6)
            try:
                flag_path.unlink(missing_ok=True)
            except Exception:
                pass
            self._probe_result_ready.emit(
                "Terminate Workflow",
                True,
                f"Stopped active MCP worker(s) and released {released} online node(s).\n\nOllama services remain ready for your next run.",
            )
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def _on_toggle_graph(self) -> None:
        expand = self.graph_btn.isChecked()
        self._graph_expanded = expand
        self.graph_btn.setText("Graph ▴" if expand else "Graph ▾")
        self.graph_btn.setStyleSheet(
            "background: #1E3A5F; border: 1px solid #3B82F6; color: #BFDBFE; border-radius: 5px; font-size: 9.5px; font-weight: 700; padding: 2px 7px;"
            if expand else
            "background: #1E293B; border: 1px solid #334155; color: #CBD5E1; border-radius: 5px; font-size: 9.5px; font-weight: 700; padding: 2px 7px;"
        )
        self.topology_graph.setVisible(expand)
        self.mode_badge.setVisible(not expand)
        self.setFixedWidth(self._base_width)
        self.adjustSize()

    def _style_pin_btn(self, on_top: bool) -> None:
        if on_top:
            self.pin_btn.setText("On Top")
            self.pin_btn.setStyleSheet("background: #1E3A5F; border: 1px solid #3B82F6; color: #BFDBFE; border-radius: 5px; font-size: 9.5px; font-weight: 700; padding: 2px 6px;")
        else:
            self.pin_btn.setText("Float")
            self.pin_btn.setStyleSheet("background: #1E293B; border: 1px solid #334155; color: #94A3B8; border-radius: 5px; font-size: 9.5px; font-weight: 600; padding: 2px 6px;")

    def _on_toggle_pin(self) -> None:
        on_top = self.pin_btn.isChecked()
        self._style_pin_btn(on_top)
        if hasattr(self, "_tray_pin_act") and self._tray_pin_act is not None:
            self._tray_pin_act.blockSignals(True)
            self._tray_pin_act.setChecked(on_top)
            self._tray_pin_act.blockSignals(False)
        flags = self.windowFlags()
        if on_top:
            flags |= C.Qt.WindowStaysOnTopHint
        else:
            flags &= ~C.Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.show()

    def _show_feedback(self, msg: str, ok: bool) -> None:
        self.feedback_lbl.setStyleSheet(f"color: {'#86EFAC' if ok else '#FCA5A5'}; font-size: 10.5px;")
        self.feedback_lbl.setText(msg)
        self.feedback_lbl.show()
        C.QTimer.singleShot(4000, self.feedback_lbl.hide)

    def _set_master_pending(self, color: str, label: str, master_id: str | None = None) -> None:
        self._master_pending_until = time.monotonic() + 1.25
        self._master_pending_color = color
        self._master_pending_label = label
        self._master_pending_id = master_id
        targets = [master_id] if (master_id and master_id in self.master_rows) else list(self.master_rows)
        for tid in targets:
            self.master_rows[tid][4].set_activity("loading", 0.0, tooltip=label, sweep_color=color)

    def on_refresh_master(self) -> None:
        self._set_master_pending("#38BDF8", "Refreshing all Masters…", None)
        self._show_feedback("Refreshing all Master stats…", True)
        self._last_codex_at = 0.0
        self.poll_async()

    def on_refresh_single_master(self, master_id: str) -> None:
        self._set_master_pending("#38BDF8", f"Refreshing {master_id.upper()} stats…", master_id)
        self._show_feedback(f"Refreshing {master_id.upper()} stats…", True)
        if master_id == "openai":
            self._last_codex_at = 0.0
        self.poll_async()

    def _show_probe_popup(self, title: str, ok: bool, detail: str) -> None:
        if title == "Terminate Workflow":
            self.abort_btn.setEnabled(True)
            self.abort_btn.setText("Stop Run")
        box = W.QMessageBox(self)
        box.setWindowTitle(title if title == "Terminate Workflow" else f"Probe Result — {title}")
        box.setIcon(W.QMessageBox.Information if ok else W.QMessageBox.Warning)
        box.setText(title if title == "Terminate Workflow" else f"{'✅ Reachable' if ok else '❌ Probe Failed'} — {title}")
        box.setInformativeText(detail)
        box.setStandardButtons(W.QMessageBox.Ok)
        box.setWindowFlags(box.windowFlags() | C.Qt.WindowStaysOnTopHint)
        box.setStyleSheet(
            "QMessageBox { background-color: #101824; color: #F1F5F9; }"
            "QLabel { color: #E2E8F0; font-size: 12px; min-width: 240px; }"
            "QPushButton { background: #1E3A5F; border: 1px solid #3B82F6; color: #FFFFFF; "
            "border-radius: 6px; padding: 5px 18px; font-weight: 700; }"
            "QPushButton:hover { background: #2563EB; }"
        )
        box.exec()

    def on_probe_master(self, master_id: str) -> None:
        self._set_master_pending("#22C55E", f"Probing {master_id.upper()} endpoint…", master_id)
        self._show_feedback(f"Probing {master_id.upper()}…", True)

        def _work():
            if hasattr(self.client, "probe_master"):
                res = self.client.probe_master(master_id)
                ok = bool(res.get("ok"))
                msg = res.get("message") or res.get("error") or "done"
                parts = []
                if res.get("http_status") is not None:
                    parts.append(f"HTTP Status: {res['http_status']}")
                if res.get("rtt_ms") is not None:
                    parts.append(f"Latency (RTT): {res['rtt_ms']} ms")
                parts.append(f"Detail: {msg}")
                detail = "\n".join(parts)
            else:
                ok, msg, detail = True, "probe ok", "Endpoint responded OK."
            self._feedback_ready.emit(f"{master_id.upper()} probe: {msg}", ok)
            self._probe_result_ready.emit(master_id.upper(), ok, detail)
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def on_select_master(self, master_id: str) -> None:
        if hasattr(self.client, "set_master_synced"):
            ok, msg = self.client.set_master_synced(master_id)
            fb = f"Master -> {master_id.upper()} ({'synced' if ok else msg})"
        else:
            self.client.store.set_master(master_id)
            ok, fb = True, f"Master switched to {master_id.upper()}"
        color = {"deepseek": "#38BDF8", "nemotron": "#91CF42", "openai": "#A78BFA"}.get(master_id, "#38BDF8")
        self._set_master_pending(color, fb, master_id)
        self._show_feedback(fb, ok)
        self.poll_async()

    def on_toggle_node(self, node_id: str, enabled: bool) -> None:
        self.client.store.set_node_enabled(node_id, enabled)
        self._show_feedback(f"{node_id} {'enabled' if enabled else 'excluded'}", True)
        self.poll_async()

    def on_node_action(self, node_id: str, action: str, model: str = "") -> None:
        labels = {
            "refresh": f"Refreshing {node_id}…",
            "probe": f"Probing {node_id}…",
            "start": f"Starting Ollama on {node_id}…",
            "stop": f"Stopping Ollama on {node_id}…",
            "switch_model": f"Loading {model} on {node_id}…",
            "unload_model": f"Unloading {model} on {node_id}…",
        }
        label = labels.get(action, f"{action} on {node_id}…")
        self._show_feedback(label, True)
        if node_id in self._node_rows:
            self._node_rows[node_id].set_pending(action, label)

        def _work():
            if action in ("refresh", "probe"):
                if action == "probe":
                    self._node_probe_visual.emit(node_id, "probing", "probing…")
                if hasattr(self.client, "find_node"):
                    node_cfg = self.client.find_node(node_id)
                    if node_cfg:
                        enabled_map = self.client.store.read().get("enabled_nodes", {})
                        t0 = time.monotonic()
                        probed = self.client.probe_node(node_cfg, enabled_map, timeout=2.5)
                        rtt_ms = round((time.monotonic() - t0) * 1000, 1)
                        count = len(probed.get("installed_models") or [])
                        online = bool(probed.get("online"))
                        err_txt = str(probed.get("error") or "")
                        auth_ok = bool(probed.get("agent_online")) and online
                        status = "online" if online else "offline"
                        self._feedback_ready.emit(f"{node_id}: {status} · {count} model(s) · {rtt_ms:.0f}ms", online)
                        if action == "probe":
                            if auth_ok:
                                self._node_probe_visual.emit(node_id, "pass", f"AUTH OK · {rtt_ms:.0f}ms")
                            else:
                                short_err = "HTTP 401" if "401" in err_txt else ("NO RESP" if not online else (err_txt[:16] or "AUTH ERR"))
                                self._node_probe_visual.emit(node_id, "fail", short_err)
                        self.poll_async()
                        return
                if action == "probe":
                    self._node_probe_visual.emit(node_id, "fail", "NO CFG")
                self._feedback_ready.emit(f"{node_id}: refreshed", True)
                self.poll_async()
                return
            res = self.client.node_action(node_id, action, model=model or None)
            ok = bool(res.get("ok"))
            msg = res.get("message") or res.get("error") or f"{action} done"
            self._feedback_ready.emit(f"{node_id}: {msg}", ok)
            self.poll_async()

        threading.Thread(target=_work, daemon=True).start()

    def poll_async(self) -> None:
        def _fetch():
            state = self.client.store.read()
            master = self.client.get_active_master()
            all_masters = self.client.get_all_masters() if hasattr(self.client, "get_all_masters") else [master]
            nodes = self.client.get_all_nodes()
            now = time.monotonic()
            if (now - self._last_codex_at) >= 60.0:
                self._codex_cache = codex_limits()
                self._last_codex_at = now
            plan_info = {}
            pp = state.get("active_plan_path")
            if pp:
                plan_info = load_json_safe(Path(pp))
            oc_ctx = opencode_active_context()
            oc_mode = oc_ctx.get("mode", "")
            cur_mode = str(state.get("active_mode") or "")
            if "fast" in str(oc_ctx.get("agent") or "").lower():
                auto_map = {
                    "plan": "auto-plan",
                    "execute": "auto-execute",
                    "analyze": "auto-verify",
                    "auto-plan": "auto-plan",
                    "auto-execute": "auto-execute",
                    "auto-verify": "auto-verify",
                }
                state["active_mode"] = auto_map.get(cur_mode, oc_mode or "auto-plan")
                # Never show AUTO-PLAN while any enabled online node is actively executing a task
                if state["active_mode"] == "auto-plan" and any(
                    n.get("online") and n.get("enabled_by_user") and n.get("current_user") and n.get("loaded_models")
                    for n in nodes
                ):
                    state["active_mode"] = "auto-execute"
            elif oc_mode and oc_mode != cur_mode:
                state["active_mode"] = oc_mode
            domains = probe_all_domains(state.get("enabled_domains") or {})
            self._snapshot_ready.emit({
                "state": state,
                "master": master,
                "all_masters": all_masters,
                "nodes": nodes,
                "domains": domains,
                "codex": self._codex_cache,
                "plan": plan_info,
                "oc_ctx": oc_ctx,
            })

        threading.Thread(target=_fetch, daemon=True).start()

    def apply_snapshot(self, snap: dict[str, Any]) -> None:
        state = snap.get("state") or {}
        master = snap.get("master") or {}
        mid = master.get("id", "deepseek")
        for k, b in self.master_btns.items():
            b.blockSignals(True)
            b.setChecked(k == mid)
            b.blockSignals(False)

        mode = str(state.get("active_mode", "plan")).upper()
        self.mode_badge.setText(mode)
        mode_colors = {
            "PLAN": ("#1E3A8A", "#BFDBFE"),
            "EXECUTE": ("#14532D", "#86EFAC"),
            "ANALYZE": ("#4C1D95", "#DDD6FE"),
            "AUTO-PLAN": ("#0E4F6E", "#7DD3FC"),
            "AUTO-EXECUTE": ("#14532D", "#86EFAC"),
            "AUTO-VERIFY": ("#4C1D95", "#DDD6FE"),
        }
        mbg, mfg = mode_colors.get(mode, ("#1E3A8A", "#BFDBFE"))
        self.mode_badge.setStyleSheet(
            f"background: {mbg}; color: {mfg}; border-radius: 5px; padding: 2px 7px; font-size: 10px; font-weight: 700;"
        )

        accents = {"deepseek": "#38BDF8", "nemotron": "#91CF42", "openai": "#A78BFA"}
        by_id = {m.get("id"): m for m in (snap.get("all_masters") or [master]) if m.get("id")}
        cx = snap.get("codex") or {}
        pending_active = time.monotonic() < getattr(self, "_master_pending_until", 0.0)
        pending_id = getattr(self, "_master_pending_id", None)

        for key, (rf, dot, name_lbl, stat_lbl, bar) in self.master_rows.items():
            m = by_id.get(key) or {"id": key, "label": key.title(), "live_usage": {}}
            live = m.get("live_usage") or {}
            accent = accents.get(key, "#38BDF8")
            is_sel = key == mid
            rf.setStyleSheet(
                f"QFrame {{ background: {'#16263A' if is_sel else '#111822'}; "
                f"border: 1px solid {accent if is_sel else '#1E293B'}; border-radius: 6px; }}"
            )
            name_lbl.setStyleSheet(f"font-weight: 700; font-size: 10.5px; color: {'#FFFFFF' if is_sel else '#94A3B8'};")
            rate = f"{live['rate']:.1f} tok/s" if live.get("rate") else "— tok/s"
            toks = int(live.get("total_tokens", 0) or 0)
            tok_txt = f"{toks / 1_000_000:.2f}M" if toks >= 1_000_000 else (f"{toks / 1_000:.1f}K" if toks >= 1_000 else str(toks))
            if key == "openai" and ("5h_avail" in cx or "week_avail" in cx):
                stat_lbl.setText(f"{rate} · 5h {cx.get('5h_avail', '—')}% · Wk {cx.get('week_avail', '—')}% avail")
            else:
                stat_lbl.setText(f"{rate} · {live.get('total_requests', 0)} req · {tok_txt} tok")

            if pending_active and pending_id == key:
                bar.set_activity(
                    "loading",
                    0.0,
                    tooltip=getattr(self, "_master_pending_label", "Working…"),
                    sweep_color=getattr(self, "_master_pending_color", accent),
                )
            elif is_sel and live.get("active"):
                bar.set_activity("active", 0.0, accent, tooltip=f"{m.get('label', key)} generating…")
            elif is_sel and live.get("rate"):
                bar.set_activity("idle", min(100.0, float(live["rate"])), accent, tooltip=f"Last speed: {rate}")
            else:
                bar.set_activity("idle", 0.0, accent, tooltip="Inactive")

        plan = snap.get("plan") or {}
        checks = plan.get("checklist") or []
        if checks:
            done = sum(1 for c in checks if c.get("status") == "passed")
            self.workflow_lbl.setText(f"Plan: {plan.get('title', 'active')} · Checklist {done}/{len(checks)} verified")
        else:
            self.workflow_lbl.setText("Checklist: no active plan")

        # Update Work Types (Application MCP) toggle chips
        for d in (snap.get("domains") or []):
            did = str(d.get("id") or "")
            btn = self.domain_btns.get(did)
            if not btn:
                continue
            en = bool(d.get("enabled"))
            st = str(d.get("status") or "stopped")
            if btn.isChecked() != en:
                btn.blockSignals(True)
                btn.setChecked(en)
                btn.blockSignals(False)
            self._style_domain_btn(btn, str(d.get("label") or did.title()), en, st, bool(d.get("app_running")))
            btn.setToolTip(f"{d.get('label', did)} [{st.upper()}]\n{d.get('detail', '')}")

        nodes = list(snap.get("nodes") or [])

        def _sort_key(n: dict[str, Any]) -> tuple[int, int, str]:
            online = bool(n.get("online"))
            locked = online and bool(n.get("agent_online")) and not n.get("orchestrator_control_enabled", True)
            involved = bool(n.get("enabled_by_user")) and not locked
            return (0 if involved else 1, 0 if online else 1, str(n.get("name") or n.get("id")).lower())

        nodes.sort(key=_sort_key)

        online_nodes = [n for n in nodes if n.get("online")]
        offline_nodes = [n for n in nodes if not n.get("online")]

        for idx, n in enumerate(online_nodes):
            nid = n["id"]
            if nid not in self._node_rows:
                row = NodeRowWidget(nid, self)
                self._node_rows[nid] = row
            row = self._node_rows[nid]
            row.update_data(n)
            if row.parentWidget() is self.offline_container:
                self.offline_box.removeWidget(row)
                self.nodes_box.insertWidget(idx, row)
                row.show()
            elif self.nodes_box.indexOf(row) != idx:
                self.nodes_box.insertWidget(idx, row)
                row.show()

        for idx, n in enumerate(offline_nodes):
            nid = n["id"]
            if nid not in self._node_rows:
                row = NodeRowWidget(nid, self)
                self._node_rows[nid] = row
            row = self._node_rows[nid]
            row.update_data(n)
            if row.parentWidget() is not self.offline_container:
                self.nodes_box.removeWidget(row)
                self.offline_box.insertWidget(idx, row)
                row.show()
            elif self.offline_box.indexOf(row) != idx:
                self.offline_box.insertWidget(idx, row)
                row.show()

        arrow = "▾" if self._show_offline else "▸"
        self.offline_toggle_btn.setText(f"Offline Nodes ({len(offline_nodes)})  {arrow}")
        self.offline_toggle_btn.setVisible(bool(offline_nodes))
        self.offline_container.setVisible(self._show_offline and bool(offline_nodes))

        # Feed live state into the sliding graphical topology viewer
        self.topology_graph.update_state(
            active_master=mid,
            active_mode=mode,
            all_masters=snap.get("all_masters") or [master],
            nodes=nodes,
        )

        self.adjustSize()

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton:
            wh = self.windowHandle()
            if wh and wh.startSystemMove():
                return
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if self._drag_pos is not None and event.buttons() & C.Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        self._drag_pos = None


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenCode Fleet v2 Orchestrator Widget")
    parser.parse_args()
    app = W.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    w = OrchestratorWidget()
    w.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
