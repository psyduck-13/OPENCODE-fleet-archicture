"""Compact detachable Always-on-Top Graph View window for Orchestrator."""
from __future__ import annotations

from typing import Any, Callable

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from orchestrator.topology_graph import TopologyGraphWidget


class OrchGraphWindow(W.QWidget):
    """Standalone compact live Topology Graph (ONLY window with Always-on-Top detach)."""

    def __init__(self, on_inspect: Callable[[], None] | None = None, parent=None):
        super().__init__(parent)
        self._on_inspect = on_inspect
        self._drag_pos: C.QPoint | None = None
        self._on_top = True
        self.attached_child: W.QWidget | None = None

        self.setWindowTitle("Fleet-Control — Orchestrator Graph")
        self.setWindowFlags(C.Qt.FramelessWindowHint | C.Qt.WindowStaysOnTopHint | C.Qt.Window)
        self.setAttribute(C.Qt.WA_TranslucentBackground, True)
        self.setFixedSize(460, 248)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(5, 5, 5, 5)
        surface = W.QFrame()
        surface.setStyleSheet("QFrame#gs { background: #0E141B; border: 1px solid #223042; border-radius: 12px; }")
        surface.setObjectName("gs")
        outer.addWidget(surface)

        lay = W.QVBoxLayout(surface)
        lay.setContentsMargins(8, 6, 8, 8)
        lay.setSpacing(5)

        hdr = W.QHBoxLayout()
        hdr.setSpacing(5)
        title = W.QLabel("Orchestrator Graph")
        title.setStyleSheet("color: #F8FAFC; font-weight: 700; font-size: 12px; background: transparent; border: 0;")
        hdr.addWidget(title)
        self.mode_badge = W.QLabel("PLAN")
        self.mode_badge.setStyleSheet("background: #1E3A8A; color: #BFDBFE; border-radius: 4px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;")
        hdr.addWidget(self.mode_badge)
        hdr.addStretch(1)

        self.pin_btn = W.QPushButton("On Top")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(True)
        self.pin_btn.setToolTip("Toggle Always on Top / Detach")
        self.pin_btn.clicked.connect(self._toggle_pin)
        self._style_pin(True)
        hdr.addWidget(self.pin_btn)

        if on_inspect is not None:
            insp_btn = W.QPushButton("Inspect")
            insp_btn.setStyleSheet(
                "QPushButton { background: #1E3A5F; border: 1px solid #3B82F6; color: #BFDBFE; border-radius: 5px; font-size: 10px; font-weight: 700; padding: 2px 7px; }"
                "QPushButton:hover { background: #2563EB; color: #FFFFFF; }"
            )
            insp_btn.clicked.connect(on_inspect)
            hdr.addWidget(insp_btn)

        close_btn = W.QPushButton("×")
        close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: 0; color: #94A3B8; font-size: 14px; font-weight: 700; padding: 0 4px; }"
            "QPushButton:hover { color: #FFFFFF; }"
        )
        close_btn.clicked.connect(self.hide)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        self.graph = TopologyGraphWidget()
        self.graph.setStyleSheet("QFrame#card { background: #131C27; border: 1px solid #223042; border-radius: 9px; }")
        lay.addWidget(self.graph, 1)

    def _style_pin(self, on_top: bool) -> None:
        if on_top:
            self.pin_btn.setText("On Top")
            self.pin_btn.setStyleSheet("background: #1E3A5F; border: 1px solid #3B82F6; color: #BFDBFE; border-radius: 5px; font-size: 10px; font-weight: 700; padding: 2px 6px;")
        else:
            self.pin_btn.setText("Float")
            self.pin_btn.setStyleSheet("background: #1E293B; border: 1px solid #334155; color: #94A3B8; border-radius: 5px; font-size: 10px; font-weight: 600; padding: 2px 6px;")

    def _toggle_pin(self) -> None:
        on_top = self.pin_btn.isChecked()
        self._on_top = on_top
        self._style_pin(on_top)
        flags = C.Qt.FramelessWindowHint | C.Qt.Window
        if on_top:
            flags |= C.Qt.WindowStaysOnTopHint
        pos = self.pos()
        self.setWindowFlags(flags)
        self.move(pos)
        self.show()

    def update_state(self, active_master: str, active_mode: str, all_masters: list[dict[str, Any]], nodes: list[dict[str, Any]]) -> None:
        m = str(active_mode or "plan").upper()
        self.mode_badge.setText(m)
        colors = {
            "PLAN": ("#1E3A8A", "#BFDBFE"),
            "EXECUTE": ("#14532D", "#86EFAC"),
            "ANALYZE": ("#4C1D95", "#DDD6FE"),
            "AUTO-PLAN": ("#0E4F6E", "#7DD3FC"),
            "AUTO-EXECUTE": ("#14532D", "#86EFAC"),
            "AUTO-VERIFY": ("#4C1D95", "#DDD6FE"),
        }
        bg, fg = colors.get(m, ("#1E3A8A", "#BFDBFE"))
        self.mode_badge.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 4px; padding: 1px 6px; font-size: 9.5px; font-weight: 700;")
        self.graph.update_state(active_master, active_mode, all_masters, nodes)

    def set_node_probe_state(self, node_id: str, state: str, text: str = "") -> None:
        self.graph.set_node_probe_state(node_id, state, text)

    def set_master_probe_state(self, master_id: str, state: str, text: str = "") -> None:
        self.graph.set_master_probe_state(master_id, state, text)

    def moveEvent(self, event: G.QMoveEvent) -> None:
        super().moveEvent(event)
        if getattr(self, "_syncing_pos", False):
            return
        if self.attached_child is not None and self.attached_child.isVisible():
            self._syncing_pos = True
            try:
                setattr(self.attached_child, "_syncing_pos", True)
                self.attached_child.move(self.x(), self.y() + self.height() - 2)
            finally:
                setattr(self.attached_child, "_syncing_pos", False)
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

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        self._drag_pos = None
