#!/usr/bin/env python3
"""Unified single-icon system tray host for OpenCode Fleet v2 widgets.

Shows ONE top tray icon tailored to what is installed on this laptop:
  - node         -> Node widget options only
  - orchestrator -> Orchestrator widget options only
  - both         -> Both Orchestrator & Node options combined under one icon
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
    sd = Path.home() / ".config" / "systemd" / "user"
    has_node = (sd / "fleet-node-agent.service").is_file() or (Path.home() / ".local/bin/node-setup").is_file()
    has_orch = (sd / "fleet-orchestrator-widget.service").is_file() or (Path.home() / ".local/bin/fleet-ui").is_file()
    if has_node and has_orch:
        return "both"
    if has_orch:
        return "orchestrator"
    return "node"


def _make_icon(color_hex: str) -> G.QIcon:
    pix = G.QPixmap(64, 64)
    pix.fill(C.Qt.transparent)
    p = G.QPainter(pix)
    p.setRenderHint(G.QPainter.Antialiasing)
    # Sleek rounded dark badge with accent border
    p.setBrush(G.QColor("#0E141B"))
    p.setPen(G.QPen(G.QColor(color_hex), 4))
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    # Status node dot (top-right corner)
    p.setPen(C.Qt.NoPen)
    p.setBrush(G.QColor(color_hex))
    p.drawEllipse(46, 10, 9, 9)
    # Two-line crisp label: "Fleet" / "Control"
    p.setPen(G.QColor("#F8FAFC"))
    f1 = p.font()
    f1.setPixelSize(16)
    f1.setBold(True)
    p.setFont(f1)
    p.drawText(C.QRectF(4, 14, 56, 20), C.Qt.AlignCenter, "Fleet")
    p.setPen(G.QColor(color_hex))
    f2 = p.font()
    f2.setPixelSize(12)
    f2.setBold(True)
    p.setFont(f2)
    p.drawText(C.QRectF(4, 33, 56, 18), C.Qt.AlignCenter, "Control")
    p.end()
    return G.QIcon(pix)


def _toggle_widget(w: W.QWidget) -> None:
    if w.isVisible():
        w.hide()
    else:
        w.showNormal()
        w.raise_()
        w.activateWindow()


def _show_widget(w: W.QWidget) -> None:
    w.showNormal()
    w.raise_()
    w.activateWindow()


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified Fleet v2 System Tray Launcher")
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

    # Single unified tray icon
    accent = "#38BDF8" if mode in ("orchestrator", "both") else "#22C55E"
    tray = W.QSystemTrayIcon(_make_icon(accent), app)
    tray.setToolTip(
        "Fleet-Control (Orchestrator + Node)" if mode == "both"
        else ("Fleet-Control (Orchestrator)" if mode == "orchestrator" else "Fleet-Control (Node)")
    )

    menu = W.QMenu()

    if orch_w is not None:
        act_so = menu.addAction("Show Orchestrator")
        act_so.triggered.connect(lambda: _show_widget(orch_w))
    if node_w is not None:
        act_sn = menu.addAction("Show Node")
        act_sn.triggered.connect(lambda: _show_widget(node_w))

    menu.addSeparator()

    if mode == "both":
        act_ref = menu.addAction("Refresh All")
        act_ref.triggered.connect(lambda: (orch_w.on_refresh_master(), node_w._on_refresh()))
    elif orch_w is not None:
        act_ref = menu.addAction("Refresh Masters")
        act_ref.triggered.connect(orch_w.on_refresh_master)
    elif node_w is not None:
        act_ref = menu.addAction("Refresh Node")
        act_ref.triggered.connect(node_w._on_refresh)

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

    act_quit = menu.addAction("Quit")
    act_quit.triggered.connect(app.quit)

    tray.setContextMenu(menu)

    def _on_tray_click(reason) -> None:
        if reason != W.QSystemTrayIcon.Trigger:
            return
        if mode == "both" and orch_w is not None and node_w is not None:
            if orch_w.isVisible() or node_w.isVisible():
                orch_w.hide()
                node_w.hide()
            else:
                _show_widget(orch_w)
                _show_widget(node_w)
        elif orch_w is not None:
            _toggle_widget(orch_w)
        elif node_w is not None:
            _toggle_widget(node_w)

    tray.activated.connect(_on_tray_click)
    tray.show()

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
