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

from orchestrator.app_launcher import ensure_domain_app, probe_all_domains
from orchestrator.fleet_client import FleetClient, codex_limits, opencode_active_context
from orchestrator.orch_graph_window import OrchGraphWindow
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

        if not online:
            self.badge.setText("OFF")
            self.badge.setStyleSheet("background: #7F1D1D; color: #FEE2E2; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        elif not enabled or locked:
            self.badge.setText("LOCK")
            self.badge.setStyleSheet("background: #334155; color: #CBD5E1; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        elif ollama_state != "active":
            self.badge.setText("INV")
            self.badge.setStyleSheet("background: #1E3A5F; color: #BFDBFE; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        elif loaded and n.get("current_user"):
            self.badge.setText("RUN")
            self.badge.setStyleSheet("background: #14532D; color: #86EFAC; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")
        else:
            self.badge.setText("IDLE")
            self.badge.setStyleSheet("background: #0F3E46; color: #67E8F9; border-radius: 3px; padding: 1px 4px; font-size: 8.5px; font-weight: 700;")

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
    _feedback_ready = C.Signal(str, bool)
    _node_probe_visual = C.Signal(str, str, str)
    _master_probe_visual = C.Signal(str, str, str)

    def __init__(self, client: FleetClient | None = None, graph_window: OrchGraphWindow | None = None, parent=None):
        super().__init__(parent)
        self.client = client or FleetClient()
        self.graph_win = graph_window
        self._cards: dict[str, InspectNodeCard] = {}
        self._last_codex_at = 0.0
        self._codex_cache: dict[str, Any] = {}
        self._slide_anim: C.QPropertyAnimation | None = None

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
        hdr.addWidget(t)
        self.mode_badge = W.QLabel("PLAN")
        hdr.addWidget(self.mode_badge)
        hdr.addStretch(1)
        self.abort_btn = W.QPushButton("Stop Run")
        self.abort_btn.setStyleSheet("QPushButton { background: #7F1D1D; border-color: #EF4444; color: #FEE2E2; padding: 2px 6px; } QPushButton:hover { background: #991B1B; }")
        self.abort_btn.clicked.connect(self.on_abort_workflow)
        hdr.addWidget(self.abort_btn)
        close_btn = W.QPushButton("▲")
        close_btn.setToolTip("Slide up to close")
        close_btn.setFixedWidth(24)
        close_btn.clicked.connect(self.slide_up)
        hdr.addWidget(close_btn)
        root.addLayout(hdr)

        # Masters row (3 compact cards with circular ring gauges)
        mrow = W.QHBoxLayout()
        mrow.setSpacing(5)
        self.master_widgets: dict[str, tuple[W.QFrame, W.QLabel, MasterRingGauge]] = {}
        for mid, label, accent in (
            ("deepseek", "DeepSeek", "#38BDF8"),
            ("nemotron", "Nemotron", "#91CF42"),
            ("openai", "OpenAI", "#A78BFA"),
        ):
            card = W.QFrame()
            card.setObjectName("card")
            card.setCursor(C.Qt.PointingHandCursor)
            card.mousePressEvent = lambda _e, k=mid: self.on_select_master(k)
            cl = W.QHBoxLayout(card)
            cl.setContentsMargins(6, 4, 5, 4)
            cl.setSpacing(4)
            info = W.QVBoxLayout()
            info.setSpacing(2)
            nl = W.QLabel(f"● {label}")
            nl.setStyleSheet("font-weight: 700; font-size: 10px; color: #F8FAFC;")
            sl = W.QLabel("—")
            sl.setObjectName("muted")
            btns = W.QHBoxLayout()
            btns.setSpacing(2)
            rb = W.QPushButton("↻")
            rb.setFixedWidth(20)
            rb.clicked.connect(lambda _=False, k=mid: self.on_refresh_master(k))
            pb = W.QPushButton("Prb")
            pb.clicked.connect(lambda _=False, k=mid: self.on_probe_master(k))
            btns.addWidget(rb)
            btns.addWidget(pb)
            info.addWidget(nl)
            info.addWidget(sl)
            info.addLayout(btns)
            cl.addLayout(info, 1)
            ring = MasterRingGauge(accent, 42)
            cl.addWidget(ring)
            mrow.addWidget(card)
            self.master_widgets[mid] = (card, sl, ring)
        root.addLayout(mrow)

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
        self._feedback_ready.connect(self._show_feedback)
        if self.graph_win is not None:
            self._node_probe_visual.connect(self.graph_win.set_node_probe_state)
            self._master_probe_visual.connect(self.graph_win.set_master_probe_state)

        self._timer = C.QTimer(self)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self.poll_async)
        self._timer.start()
        self.poll_async()

    def _anchor_pos(self) -> C.QPoint:
        if self.graph_win is not None and self.graph_win.isVisible():
            return C.QPoint(self.graph_win.x(), self.graph_win.y() + self.graph_win.height() - 2)
        screen = W.QApplication.primaryScreen()
        geo = screen.availableGeometry() if screen else C.QRect(0, 0, 1920, 1080)
        return C.QPoint(geo.right() - PANEL_WIDTH - 14, geo.top() + 12)

    def slide_down(self) -> None:
        self.adjustSize()
        target = self._anchor_pos()
        start = C.QPoint(target.x(), target.y() - 36)
        if self._slide_anim and self._slide_anim.state() == C.QAbstractAnimation.Running:
            self._slide_anim.stop()
        self.move(start)
        self.showNormal()
        self.raise_()
        self.activateWindow()
        anim = C.QPropertyAnimation(self, b"pos", self)
        anim.setDuration(220)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setEasingCurve(C.QEasingCurve.OutCubic)
        self._slide_anim = anim
        anim.start()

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

    def _show_feedback(self, msg: str, ok: bool) -> None:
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
            subprocess.run(["pkill", "-TERM", "-f", "mcp_server/server.py"], capture_output=True, timeout=3)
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
            self._feedback_ready.emit(f"Stopped active run · released {rel} node(s)", True)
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
            oc_ctx = opencode_active_context()
            oc_mode = oc_ctx.get("mode", "")
            cur_mode = str(state.get("active_mode") or "")
            if "fast" in str(oc_ctx.get("agent") or "").lower():
                auto_map = {"plan": "auto-plan", "execute": "auto-execute", "analyze": "auto-verify", "auto-plan": "auto-plan", "auto-execute": "auto-execute", "auto-verify": "auto-verify"}
                state["active_mode"] = auto_map.get(cur_mode, oc_mode or "auto-plan")
                if state["active_mode"] == "auto-plan" and any(n.get("online") and n.get("enabled_by_user") and n.get("current_user") and n.get("loaded_models") for n in nodes):
                    state["active_mode"] = "auto-execute"
            elif oc_mode and oc_mode != cur_mode:
                state["active_mode"] = oc_mode
            self._snapshot_ready.emit({
                "state": state,
                "master": master,
                "all_masters": all_masters,
                "nodes": nodes,
                "domains": probe_all_domains(state.get("enabled_domains") or {}),
                "codex": self._codex_cache,
            })

        threading.Thread(target=_fetch, daemon=True).start()

    def apply_snapshot(self, snap: dict[str, Any]) -> None:
        state = snap["state"]
        mid = str((snap.get("master") or {}).get("id") or "deepseek")
        mode = str(state.get("active_mode") or "plan").upper()
        self.mode_badge.setText(mode)
        mcols = {"PLAN": ("#1E3A8A", "#BFDBFE"), "EXECUTE": ("#14532D", "#86EFAC"), "ANALYZE": ("#4C1D95", "#DDD6FE"), "AUTO-PLAN": ("#0E4F6E", "#7DD3FC"), "AUTO-EXECUTE": ("#14532D", "#86EFAC"), "AUTO-VERIFY": ("#4C1D95", "#DDD6FE")}
        mbg, mfg = mcols.get(mode, ("#1E3A8A", "#BFDBFE"))
        self.mode_badge.setStyleSheet(f"background: {mbg}; color: {mfg}; border-radius: 4px; padding: 1px 6px; font-size: 9px; font-weight: 700;")

        by_id = {m.get("id"): m for m in (snap.get("all_masters") or []) if m.get("id")}
        cx = snap.get("codex") or {}
        accents = {"deepseek": "#38BDF8", "nemotron": "#91CF42", "openai": "#A78BFA"}
        for key, (card, sl, ring) in self.master_widgets.items():
            m = by_id.get(key) or {}
            live = m.get("live_usage") or {}
            acc = accents[key]
            sel = key == mid
            card.setStyleSheet(f"QFrame#card {{ background: {'#16263A' if sel else '#131C27'}; border: 1.5px solid {acc if sel else '#223042'}; border-radius: 8px; }}")
            rate = float(live.get("rate") or 0.0)
            if key == "openai" and "5h_avail" in cx:
                avail = float(cx.get("5h_avail", 0))
                sl.setText(f"Wk {cx.get('week_avail', '—')}%")
                ring.set_data(avail, f"{avail:.0f}%", "5h", acc, active=sel)
            else:
                sl.setText(f"{live.get('total_requests', 0)} req")
                ring.set_data(min(100.0, rate / 2.0), f"{rate:.0f}" if rate else "—", "t/s" if rate else "", acc, active=bool(live.get("active")))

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

        nodes = list(snap.get("nodes") or [])
        nodes.sort(key=lambda n: (0 if n.get("enabled_by_user") else 1, 0 if n.get("online") else 1, str(n.get("name") or n.get("id")).lower()))
        for idx, n in enumerate(nodes):
            nid = str(n["id"])
            if nid not in self._cards:
                self._cards[nid] = InspectNodeCard(nid, self)
            card = self._cards[nid]
            card.update_data(n)
            self.nodes_grid.addWidget(card, idx // 2, idx % 2)

        if self.graph_win is not None:
            self.graph_win.update_state(mid, mode, snap.get("all_masters") or [], nodes)
        self.adjustSize()
