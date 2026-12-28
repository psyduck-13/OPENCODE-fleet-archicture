"""Shared design system & frameless draggable shell for all Fleet-Control windows.

Matches `OrchGraphWindow` and `OrchInspectWindow` so every window shares one
cohesive dark palette, rounded borderless chrome, typography, and button styling.
"""
from __future__ import annotations

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

# Exact shared color palette (matches Graph View & Inspection & Setup)
BG_SHELL = "#0E141B"
BG_CARD = "#131C27"
BG_ROW = "#111923"
BG_INPUT = "#0B1219"
BORDER = "#223042"
BORDER_HOVER = "#60A5FA"
TEXT_PRIMARY = "#F8FAFC"
TEXT_BODY = "#E2E8F0"
TEXT_MUTED = "#94A3B8"
ACCENT_BLUE = "#38BDF8"
ACCENT_GREEN = "#22C55E"
ACCENT_PURPLE = "#A78BFA"
ACCENT_AMBER = "#F59E0B"
ACCENT_RED = "#EF4444"

SHARED_STYLE = f"""
QWidget {{ color: {TEXT_BODY}; font-family: Ubuntu Sans, Sans-Serif; font-size: 11px; }}
QFrame#shell {{ background: {BG_SHELL}; border: 1px solid {BORDER}; border-radius: 12px; }}
QFrame#section {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame#card {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 8px; }}
QFrame#taskRow {{ background: {BG_ROW}; border: 1px solid {BORDER}; border-radius: 8px; }}
QLabel {{ background: transparent; border: 0; }}
QLabel#title {{ font-size: 13px; font-weight: 700; color: {TEXT_PRIMARY}; }}
QLabel#subtitle {{ font-size: 9.5px; color: {TEXT_MUTED}; }}
QLabel#section {{ font-size: 9px; font-weight: 700; color: {TEXT_MUTED}; letter-spacing: 0.5px; background: transparent; border: 0; border-radius: 0; padding: 0; }}
QScrollArea {{ background: transparent; border: 0; }}
QComboBox {{ background: {BG_INPUT}; border: 1px solid #334155; border-radius: 5px; padding: 3px 6px; color: {TEXT_PRIMARY}; font-size: 10px; }}
QComboBox QAbstractItemView {{ background: rgba(15, 23, 42, 240); color: {TEXT_PRIMARY}; selection-background-color: #2563EB; border: 1px solid #475569; }}
QProgressBar {{ background: {BG_CARD}; border: 1px solid {BORDER}; border-radius: 5px; text-align: center; color: {TEXT_PRIMARY}; font-weight: 700; font-size: 9.5px; min-height: 16px; }}
QProgressBar::chunk {{ background: {ACCENT_GREEN}; border-radius: 4px; }}
QTableWidget {{ background: {BG_ROW}; border: 1px solid {BORDER}; border-radius: 8px; gridline-color: #1A2433; color: {TEXT_BODY}; font-size: 10px; }}
QHeaderView::section {{ background: {BG_CARD}; color: {TEXT_MUTED}; border: 0; border-bottom: 1px solid {BORDER}; padding: 5px 6px; font-weight: 700; font-size: 9px; }}
QPushButton {{ background: #1E293B; border: 1px solid #334155; color: {TEXT_BODY}; border-radius: 5px; padding: 3px 9px; font-size: 10px; font-weight: 700; }}
QPushButton:hover {{ background: #2A3A4F; border-color: {BORDER_HOVER}; }}
QPushButton:pressed {{ background: #0F172A; }}
QPushButton:disabled {{ background: #161F2B; border-color: #243040; color: #475569; }}
QPushButton#primary {{ background: #14532D; border: 1px solid {ACCENT_GREEN}; color: #ECFDF5; }}
QPushButton#primary:hover {{ background: #166534; }}
QPushButton#primary:disabled {{ background: #161F2B; border-color: #243040; color: #475569; }}
QPushButton#closeBtn {{ background: transparent; border: 0; color: {TEXT_MUTED}; font-size: 15px; font-weight: 700; padding: 0 5px; }}
QPushButton#closeBtn:hover {{ color: #FFFFFF; }}
"""


def make_close_button(target: W.QWidget) -> W.QPushButton:
    btn = W.QPushButton("×")
    btn.setObjectName("closeBtn")
    btn.setToolTip("Close")
    btn.setFixedWidth(24)
    btn.clicked.connect(target.close)
    return btn


class FramelessMixin:
    """Adds drag-anywhere support to frameless translucent Fleet-Control windows."""

    def init_frameless(self, on_top: bool = True) -> None:
        flags = C.Qt.FramelessWindowHint | C.Qt.Window
        if on_top:
            flags |= C.Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(C.Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(SHARED_STYLE)
        self._drag_pos: C.QPoint | None = None

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton:
            wh = self.windowHandle()
            if wh and wh.startSystemMove():
                return
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if getattr(self, "_drag_pos", None) is not None and event.buttons() & C.Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event: G.QMouseEvent) -> None:
        self._drag_pos = None
