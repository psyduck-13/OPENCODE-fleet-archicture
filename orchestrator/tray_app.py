#!/usr/bin/env python3
"""Unified single-control launcher for OpenCode Fleet v2 widgets.

GNOME Shell squashes QSystemTrayIcon pixmaps into a tiny ~22x22 square, so this
uses a crisp, always-on-top rectangular `Fleet-Control` pill button (~118x30px,
~3 cm wide) that opens the unified role-aware menu:
  - node         -> Show Node, Refresh Node, Always on Top, Quit
  - orchestrator -> Show Orchestrator, Refresh Masters, Always on Top, Quit
  - both         -> Show Orchestrator, Show Node, Refresh All, Always on Top, Quit
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from node.node_widget import NodeWidget
from orchestrator.orchestrator_widget import OrchestratorWidget


def detect_installed_mode() -> str:
    mode_file = Path.home() / ".config" / "fleet-v2" / "install_mode.txt"
    if mode_file.is_file():
        val = mode_file.read_text(encoding="utf-8").strip().lower()
        if val in ("node", "orchestrator", "both"):
            return val
    sd = Path.home() / ".config" / "systemd" / "user"
    lbin = Path.home() / ".local" / "bin"
    has_node = (
        (sd / "fleet-node-agent.service").is_file()
        or (lbin / "node-setup").is_file()
        or (lbin / "node-setup.cmd").is_file()
    )
    has_orch = (
        (sd / "fleet-orchestrator-widget.service").is_file()
        or (lbin / "fleet-ui").is_file()
        or (lbin / "fleet-ui.cmd").is_file()
    )
    if has_node and has_orch:
        return "both"
    if has_orch:
        return "orchestrator"
    return "node"


def _show_widget(w: W.QWidget) -> None:
    w.showNormal()
    w.raise_()
    w.activateWindow()


class FleetControlPill(W.QWidget):
    """Draggable ~3 cm wide always-on-top `Fleet-Control` launcher pill button."""

    def __init__(self, accent: str, menu: W.QMenu, on_left_click) -> None:
        super().__init__()
        self._menu = menu
        self._on_left_click = on_left_click
        self._drag_pos: C.QPoint | None = None
        self._moved = False

        self.setWindowTitle("Fleet-Control")
        self.setWindowFlags(C.Qt.FramelessWindowHint | C.Qt.WindowStaysOnTopHint | C.Qt.Window)
        self.setAttribute(C.Qt.WA_TranslucentBackground, True)
        self.setFixedSize(124, 32)  # ~3.2 cm wide on standard 96-110 DPI laptop screens

        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.pill = W.QFrame()
        self.pill.setStyleSheet(
            f"QFrame {{ background: #0E141B; border: 1.5px solid {accent}; border-radius: 15px; }}"
            f"QFrame:hover {{ background: #162231; }}"
        )
        pl = W.QHBoxLayout(self.pill)
        pl.setContentsMargins(11, 0, 11, 0)
        pl.setSpacing(6)
        dot = W.QLabel("●")
        dot.setStyleSheet(f"color: {accent}; font-size: 11px; background: transparent; border: 0;")
        txt = W.QLabel("Fleet-Control")
        txt.setStyleSheet("color: #F8FAFC; font-size: 12px; font-weight: 700; background: transparent; border: 0;")
        pl.addWidget(dot)
        pl.addWidget(txt)
        lay.addWidget(self.pill)

        # Position cleanly near top-right corner of primary screen
        screen = W.QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            self.move(geo.right() - self.width() - 18, geo.top() + 8)

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.RightButton:
            self._menu.exec(event.globalPosition().toPoint())
            return
        if event.button() == C.Qt.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._moved = False

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if self._drag_pos is not None and event.buttons() & C.Qt.LeftButton:
            self._moved = True
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton and not self._moved:
            self._menu.exec(self.mapToGlobal(C.QPoint(0, self.height() + 4)))
        self._drag_pos = None


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified Fleet-Control Launcher")
    parser.add_argument("--mode", choices=("auto", "node", "orchestrator", "both"), default="auto")
    parser.add_argument("--agent-url", default=os.environ.get("FLEET_AGENT_URL", "http://127.0.0.1:9100"))
    args = parser.parse_args()

    mode = detect_installed_mode() if args.mode == "auto" else args.mode
    app = W.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    orch_w: OrchestratorWidget | None = None
    node_w: NodeWidget | None = None

    if mode in ("orchestrator", "both"):
        orch_w = OrchestratorWidget(show_tray=False)
    if mode in ("node", "both"):
        node_w = NodeWidget(agent_url=args.agent_url, show_tray=False)

    accent = "#38BDF8" if mode in ("orchestrator", "both") else "#22C55E"

    menu = W.QMenu()
    menu.setStyleSheet(
        "QMenu { background: #101824; color: #F1F5F9; border: 1px solid #334155; border-radius: 8px; padding: 4px; }"
        "QMenu::item { padding: 6px 14px; border-radius: 5px; font-size: 12px; }"
        "QMenu::item:selected { background: #2563EB; color: #FFFFFF; }"
    )

    if orch_w is not None:
        menu.addAction("Show Orchestrator").triggered.connect(lambda: _show_widget(orch_w))
    if node_w is not None:
        menu.addAction("Show Node").triggered.connect(lambda: _show_widget(node_w))

    menu.addSeparator()

    if mode == "both":
        menu.addAction("Refresh All").triggered.connect(lambda: (orch_w.on_refresh_master(), node_w._on_refresh()))
    elif orch_w is not None:
        menu.addAction("Refresh Masters").triggered.connect(orch_w.on_refresh_master)
    elif node_w is not None:
        menu.addAction("Refresh Node").triggered.connect(node_w._on_refresh)

    act_pin = menu.addAction("Always on Top")
    act_pin.setCheckable(True)
    act_pin.setChecked(True)

    def _set_all_pin(checked: bool) -> None:
        if orch_w is not None:
            orch_w.pin_btn.setChecked(checked)
            orch_w._on_toggle_pin()
        if node_w is not None:
            node_w.pin_btn.setChecked(checked)
            node_w._on_toggle_pin()

    act_pin.triggered.connect(_set_all_pin)
    menu.addSeparator()
    menu.addAction("Quit").triggered.connect(app.quit)

    pill = FleetControlPill(accent, menu, None)
    pill.show()

    # Show widgets neatly side-by-side when both are enabled
    if orch_w is not None and node_w is not None:
        orch_w.move(80, 70)
        node_w.move(520, 70)
        orch_w.show()
        node_w.show()
    elif orch_w is not None:
        orch_w.show()
    elif node_w is not None:
        node_w.show()

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
