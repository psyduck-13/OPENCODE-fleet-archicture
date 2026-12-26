"""Shared PySide6 circular speedometer gauges & thermometer widgets for Fleet-Control UI v3."""
from __future__ import annotations

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W


class RadialGauge(W.QWidget):
    """Compact circular speedometer-style gauge for CPU, RAM, or GPU."""

    def __init__(self, label: str, accent: str, size: tuple[int, int] = (74, 72), parent=None):
        super().__init__(parent)
        self._label = label
        self._accent = G.QColor(accent)
        self._value = 0.0
        self._sub = ""
        self._na = False
        self.setFixedSize(size[0], size[1])

    def set_value(self, pct: float, sub: str = "", na: bool = False) -> None:
        self._value = max(0.0, min(100.0, float(pct)))
        self._sub = sub
        self._na = na
        self.update()

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        w, h = self.width(), self.height()
        d = min(w, h) - 18
        rect = C.QRectF((w - d) / 2.0, 5.0, d, d)

        p.setPen(G.QPen(G.QColor("#1E293B"), 6, C.Qt.SolidLine, C.Qt.RoundCap))
        p.drawArc(rect, 225 * 16, -270 * 16)

        if not self._na and self._value > 0:
            col = self._accent
            if self._value >= 88:
                col = G.QColor("#EF4444")
            elif self._value >= 70:
                col = G.QColor("#F59E0B")
            p.setPen(G.QPen(col, 6, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawArc(rect, 225 * 16, -int(270 * 16 * (self._value / 100.0)))

        p.setPen(G.QColor("#F8FAFC" if not self._na else "#64748B"))
        f = p.font()
        f.setPointSize(10)
        f.setBold(True)
        p.setFont(f)
        p.drawText(rect.adjusted(0, -1, 0, 0), C.Qt.AlignCenter, "N/A" if self._na else f"{self._value:.0f}%")

        f2 = p.font()
        f2.setPointSize(7)
        f2.setBold(True)
        p.setFont(f2)
        p.setPen(G.QColor("#94A3B8"))
        p.drawText(C.QRectF(0, rect.bottom() - 8, w, 12), C.Qt.AlignCenter, self._label)

        if self._sub:
            f3 = p.font()
            f3.setPointSize(6)
            f3.setBold(False)
            p.setFont(f3)
            p.setPen(G.QColor("#64748B"))
            p.drawText(C.QRectF(0, h - 11, w, 11), C.Qt.AlignCenter, self._sub)
        p.end()


class MasterRingGauge(W.QWidget):
    """Full 360-degree circular ring gauge for Master endpoints (tok/s or quota %)."""

    def __init__(self, accent: str = "#38BDF8", size: int = 58, parent=None):
        super().__init__(parent)
        self._accent = G.QColor(accent)
        self._pct = 0.0
        self._center = "—"
        self._sub = ""
        self._active = False
        self.setFixedSize(size, size)

    def set_data(self, pct: float, center: str, sub: str = "", accent: str | None = None, active: bool = False) -> None:
        self._pct = max(0.0, min(100.0, float(pct)))
        self._center = center
        self._sub = sub
        self._active = active
        if accent:
            self._accent = G.QColor(accent)
        self.update()

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        s = min(self.width(), self.height())
        rect = C.QRectF(5, 5, s - 10, s - 10)

        p.setPen(G.QPen(G.QColor("#1E293B"), 5, C.Qt.SolidLine, C.Qt.RoundCap))
        p.drawArc(rect, 0, 360 * 16)

        if self._pct > 0 or self._active:
            span = max(8.0, self._pct) if self._active and self._pct <= 0 else self._pct
            p.setPen(G.QPen(self._accent, 5, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawArc(rect, 90 * 16, -int(360 * 16 * (span / 100.0)))

        p.setPen(G.QColor("#F8FAFC"))
        f1 = p.font()
        f1.setPointSize(9)
        f1.setBold(True)
        p.setFont(f1)
        p.drawText(rect.adjusted(0, -6 if self._sub else 0, 0, 0), C.Qt.AlignCenter, self._center)

        if self._sub:
            p.setPen(G.QColor("#94A3B8"))
            f2 = p.font()
            f2.setPointSize(6)
            f2.setBold(False)
            p.setFont(f2)
            p.drawText(rect.adjusted(0, 12, 0, 0), C.Qt.AlignCenter, self._sub)
        p.end()


class TempBar(W.QWidget):
    """Compact vertical red thermometer bar."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._temp: float | None = None
        self.setFixedSize(36, 78)

    def set_temp(self, temp_c: float | None) -> None:
        self._temp = float(temp_c) if temp_c is not None else None
        self.update()

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        w, h = self.width(), self.height()
        txt = f"{self._temp:.0f}°C" if self._temp is not None else "N/A"
        f = p.font()
        f.setPointSize(7)
        f.setBold(True)
        p.setFont(f)
        p.setPen(G.QColor("#FCA5A5" if self._temp is not None else "#64748B"))
        p.drawText(C.QRectF(0, 0, w, 13), C.Qt.AlignCenter, txt)

        track = C.QRectF(w / 2.0 - 4.5, 16, 9, h - 30)
        p.setPen(C.Qt.NoPen)
        p.setBrush(G.QColor("#1E293B"))
        p.drawRoundedRect(track, 4.5, 4.5)

        if self._temp is not None:
            frac = max(0.08, min(1.0, (self._temp - 20.0) / 80.0))
            fill_h = track.height() * frac
            fill = C.QRectF(track.left() + 1, track.bottom() - fill_h, track.width() - 2, fill_h)
            grad = G.QLinearGradient(0, fill.bottom(), 0, fill.top())
            grad.setColorAt(0.0, G.QColor("#F97316"))
            grad.setColorAt(0.6, G.QColor("#EF4444"))
            grad.setColorAt(1.0, G.QColor("#DC2626"))
            p.setBrush(grad)
            p.drawRoundedRect(fill, 3.5, 3.5)

        p.setPen(G.QColor("#94A3B8"))
        f2 = p.font()
        f2.setPointSize(6)
        f2.setBold(True)
        p.setFont(f2)
        p.drawText(C.QRectF(0, h - 12, w, 11), C.Qt.AlignCenter, "TEMP")
        p.end()
