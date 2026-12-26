"""Compact detachable Always-on-Top Graph View window for Worker Node."""
from __future__ import annotations

from typing import Any, Callable

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W


class NodeGraphWindow(W.QWidget):
    """Standalone compact Connected Orchestrators graph (ONLY node window with Always-on-Top)."""

    def __init__(self, graph_widget: W.QWidget, on_inspect: Callable[[], None] | None = None, parent=None):
        super().__init__(parent)
        self._drag_pos: C.QPoint | None = None
        self.attached_child: W.QWidget | None = None

        self.setWindowTitle("Fleet-Control — Node Graph")
        self.setWindowFlags(C.Qt.FramelessWindowHint | C.Qt.WindowStaysOnTopHint | C.Qt.Window)
        self.setAttribute(C.Qt.WA_TranslucentBackground, True)
        self.setFixedSize(376, 178)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(5, 5, 5, 5)
        surface = W.QFrame()
        surface.setObjectName("gs")
        surface.setStyleSheet("QFrame#gs { background: #0E141B; border: 1px solid #223042; border-radius: 12px; }")
        outer.addWidget(surface)

        lay = W.QVBoxLayout(surface)
        lay.setContentsMargins(8, 6, 8, 8)
        lay.setSpacing(5)

        hdr = W.QHBoxLayout()
        hdr.setSpacing(5)
        title = W.QLabel("Node Graph")
        title.setStyleSheet("color: #F8FAFC; font-weight: 700; font-size: 12px; background: transparent; border: 0;")
        hdr.addWidget(title)
        hdr.addStretch(1)

        self.pin_btn = W.QPushButton("On Top")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(True)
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

        self.graph = graph_widget
        self.graph.setStyleSheet("QFrame#card { background: #131C27; border: 1px solid #223042; border-radius: 9px; }")
        self.graph.show()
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
        self._style_pin(on_top)
        flags = C.Qt.FramelessWindowHint | C.Qt.Window
        if on_top:
            flags |= C.Qt.WindowStaysOnTopHint
        pos = self.pos()
        self.setWindowFlags(flags)
        self.move(pos)
        self.show()

    def moveEvent(self, event: G.QMoveEvent) -> None:
        super().moveEvent(event)
        if self.attached_child is not None and self.attached_child.isVisible():
            self.attached_child.move(self.x(), self.y() + self.height() - 2)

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
