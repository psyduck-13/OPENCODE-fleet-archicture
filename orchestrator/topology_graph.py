"""Live animated Bezier topology graph for OpenCode Fleet v2 (30 FPS).

Visualizes:
  [Masters: DeepSeek / Nemotron / OpenAI]  <-->  [OpenCode Hub (mode)]  <-->  [All Worker Nodes]

Shows glowing animated data-flow particles along active Bezier channels,
distinct visual states for online/involved/idle/locked/offline nodes, and
the currently selected Master & mode.
"""
from __future__ import annotations

import math
from typing import Any

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W


def _bezier(p0: C.QPointF, p1: C.QPointF, p2: C.QPointF, p3: C.QPointF, t: float) -> C.QPointF:
    mt = 1.0 - t
    return C.QPointF(
        mt**3 * p0.x() + 3 * mt**2 * t * p1.x() + 3 * mt * t**2 * p2.x() + t**3 * p3.x(),
        mt**3 * p0.y() + 3 * mt**2 * t * p1.y() + 3 * mt * t**2 * p2.y() + t**3 * p3.y(),
    )


MASTER_META = (
    ("deepseek", "DeepSeek DGX", "#38BDF8"),
    ("nemotron", "Nemotron", "#91CF42"),
    ("openai", "OpenAI GPT", "#A78BFA"),
)


class TopologyGraphWidget(W.QFrame):
    """Animated QPainter topology viewer embedded on the right side of the Orchestrator widget."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setMinimumWidth(390)
        self.setMinimumHeight(360)

        self._active_master = "deepseek"
        self._active_mode = "plan"
        self._masters_live: dict[str, dict[str, Any]] = {}
        self._nodes: list[dict[str, Any]] = []
        self._phase = 0.0

        self._timer = C.QTimer(self)
        self._timer.setInterval(33)  # ~30 FPS
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.018) % 1.0
        if self.isVisible():
            self.update()

    def update_state(
        self,
        active_master: str,
        active_mode: str,
        all_masters: list[dict[str, Any]],
        nodes: list[dict[str, Any]],
    ) -> None:
        self._active_master = active_master
        self._active_mode = active_mode.upper()
        self._masters_live = {m.get("id", ""): (m.get("live_usage") or {}) for m in all_masters}
        self._nodes = list(nodes)
        self.update()

    def _draw_curve_with_particles(
        self,
        p: G.QPainter,
        start: C.QPointF,
        end: C.QPointF,
        color_hex: str,
        active: bool,
        online: bool,
        bidirectional: bool = True,
    ) -> None:
        dx = (end.x() - start.x()) * 0.5
        c1 = C.QPointF(start.x() + dx, start.y())
        c2 = C.QPointF(end.x() - dx, end.y())
        path = G.QPainterPath(start)
        path.cubicTo(c1, c2, end)

        col = G.QColor(color_hex)
        if not online:
            pen = G.QPen(G.QColor(100, 116, 139, 75), 1.2, C.Qt.DashLine)
            p.setPen(pen)
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)
            return

        if active:
            # Soft glow underlay
            glow = G.QColor(col)
            glow.setAlpha(60)
            p.setPen(G.QPen(glow, 6.0, C.Qt.SolidLine, C.Qt.RoundCap))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)
            pen = G.QPen(col, 2.2, C.Qt.SolidLine, C.Qt.RoundCap)
            p.setPen(pen)
            p.drawPath(path)

            # Animated data-flow particles (forward & optional return)
            p.setPen(C.Qt.NoPen)
            for k in range(3):
                t = (self._phase + k / 3.0) % 1.0
                pt = _bezier(start, c1, c2, end, t)
                p.setBrush(G.QColor(255, 255, 255, 220))
                p.drawEllipse(pt, 3.3, 3.3)
                p.setBrush(col)
                p.drawEllipse(pt, 2.2, 2.2)
                if bidirectional:
                    t_back = (1.0 - (self._phase + (k + 0.5) / 3.0)) % 1.0
                    pt2 = _bezier(start, c1, c2, end, t_back)
                    p.setBrush(G.QColor(col.red(), col.green(), col.blue(), 190))
                    p.drawEllipse(pt2, 2.6, 2.6)
        else:
            muted = G.QColor(col)
            muted.setAlpha(95)
            p.setPen(G.QPen(muted, 1.4, C.Qt.SolidLine))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)

    def _draw_box(
        self,
        p: G.QPainter,
        rect: C.QRectF,
        title: str,
        subtitle: str,
        accent_hex: str,
        highlighted: bool,
        offline: bool = False,
    ) -> None:
        bg = G.QColor("#111A26" if not offline else "#12151C")
        if highlighted:
            bg = G.QColor("#17263A")
        border = G.QColor(accent_hex if highlighted else ("#334155" if not offline else "#2B2026"))
        p.setBrush(bg)
        p.setPen(G.QPen(border, 1.8 if highlighted else 1.0))
        p.drawRoundedRect(rect, 8, 8)

        # Status dot
        p.setPen(C.Qt.NoPen)
        dot_col = G.QColor("#EF4444" if offline else accent_hex)
        if not highlighted and not offline:
            dot_col.setAlpha(155)
        p.setBrush(dot_col)
        p.drawEllipse(C.QPointF(rect.left() + 11, rect.top() + 15), 3.8, 3.8)

        # Title
        p.setPen(G.QColor("#F8FAFC" if (highlighted or not offline) else "#64748B"))
        f1 = p.font()
        f1.setPointSize(8)
        f1.setBold(True)
        p.setFont(f1)
        p.drawText(C.QRectF(rect.left() + 20, rect.top() + 5, rect.width() - 24, 18), C.Qt.AlignVCenter | C.Qt.AlignLeft, title)

        # Subtitle
        p.setPen(G.QColor("#94A3B8" if not offline else "#64748B"))
        f2 = p.font()
        f2.setPointSize(7)
        f2.setBold(False)
        p.setFont(f2)
        p.drawText(C.QRectF(rect.left() + 10, rect.top() + 23, rect.width() - 14, 15), C.Qt.AlignVCenter | C.Qt.AlignLeft, subtitle)

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)

        w = float(self.width())
        h = float(self.height())

        # Header
        p.setPen(G.QColor("#94A3B8"))
        hf = p.font()
        hf.setPointSize(8)
        hf.setBold(True)
        p.setFont(hf)
        p.drawText(C.QRectF(12, 8, w - 24, 18), C.Qt.AlignLeft | C.Qt.AlignVCenter, "LIVE FLEET TOPOLOGY & DATA FLOW")

        top_y = 36.0
        usable_h = max(240.0, h - top_y - 36.0)

        # Column positions
        box_h = 42.0
        m_w = 108.0
        hub_w = 96.0
        n_w = 128.0

        m_x = 12.0
        hub_x = (w - hub_w) / 2.0 - 8.0
        n_x = w - n_w - 12.0
        hub_rect = C.QRectF(hub_x, top_y + usable_h / 2.0 - 30.0, hub_w, 60.0)
        hub_left = C.QPointF(hub_rect.left(), hub_rect.center().y())
        hub_right = C.QPointF(hub_rect.right(), hub_rect.center().y())

        # Compute Master rects (left column)
        master_rects: list[tuple[str, str, str, C.QRectF, bool]] = []
        m_gap = (usable_h - len(MASTER_META) * box_h) / max(1, len(MASTER_META) + 1)
        for idx, (mid, label, accent) in enumerate(MASTER_META):
            y = top_y + m_gap * (idx + 1) + box_h * idx
            rect = C.QRectF(m_x, y, m_w, box_h)
            is_sel = mid == self._active_master
            master_rects.append((mid, label, accent, rect, is_sel))

        # Compute Node rects (right column)
        nodes = self._nodes or []
        n_count = max(1, len(nodes))
        n_box_h = min(44.0, max(34.0, (usable_h - 8.0 * (n_count + 1)) / n_count))
        n_gap = (usable_h - n_count * n_box_h) / (n_count + 1)
        node_rects: list[tuple[dict[str, Any], C.QRectF]] = []
        for idx, node in enumerate(nodes):
            y = top_y + n_gap * (idx + 1) + n_box_h * idx
            node_rects.append((node, C.QRectF(n_x, y, n_w, n_box_h)))

        # 1. Draw curves behind boxes
        for mid, label, accent, rect, is_sel in master_rects:
            live = self._masters_live.get(mid) or {}
            is_active = is_sel and bool(live.get("active"))
            self._draw_curve_with_particles(
                p,
                C.QPointF(rect.right(), rect.center().y()),
                hub_left,
                accent,
                active=is_active or (is_sel and bool(live.get("rate"))),
                online=True,
                bidirectional=True,
            )

        for node, rect in node_rects:
            online = bool(node.get("online"))
            enabled = bool(node.get("enabled_by_user"))
            locked = online and bool(node.get("agent_online")) and not node.get("orchestrator_control_enabled", True)
            busy = online and bool(node.get("current_user")) and bool(node.get("loaded_models"))
            ollama_up = online and node.get("ollama_status") == "active"
            if not online:
                col = "#EF4444"
            elif busy:
                col = "#22C55E"
            elif not enabled or locked:
                col = "#F59E0B"
            elif ollama_up:
                col = "#38BDF8"
            else:
                col = "#64748B"
            self._draw_curve_with_particles(
                p,
                hub_right,
                C.QPointF(rect.left(), rect.center().y()),
                col,
                active=busy or (enabled and ollama_up and bool(node.get("loaded_models"))),
                online=online and enabled and not locked,
                bidirectional=True,
            )

        # 2. Draw Master boxes
        for mid, label, accent, rect, is_sel in master_rects:
            live = self._masters_live.get(mid) or {}
            rate = f"{live['rate']:.0f} tok/s" if live.get("rate") else ("active" if is_sel else "standby")
            self._draw_box(p, rect, label, rate, accent, highlighted=is_sel, offline=False)

        # 3. Draw center OpenCode Hub
        mode_colors = {"PLAN": "#3B82F6", "EXECUTE": "#22C55E", "ANALYZE": "#A78BFA"}
        hc = mode_colors.get(self._active_mode, "#38BDF8")
        # Gentle breathing pulse ring on OpenCode hub
        pulse = 2.0 + 2.5 * (0.5 + 0.5 * math.sin(self._phase * math.tau))
        ring_col = G.QColor(hc)
        ring_col.setAlpha(70)
        p.setBrush(C.Qt.NoBrush)
        p.setPen(G.QPen(ring_col, pulse))
        p.drawRoundedRect(hub_rect.adjusted(-3, -3, 3, 3), 12, 12)

        p.setBrush(G.QColor("#0F172A"))
        p.setPen(G.QPen(G.QColor(hc), 2.0))
        p.drawRoundedRect(hub_rect, 10, 10)
        p.setPen(G.QColor("#F8FAFC"))
        f_hub = p.font()
        f_hub.setPointSize(9)
        f_hub.setBold(True)
        p.setFont(f_hub)
        p.drawText(C.QRectF(hub_rect.left(), hub_rect.top() + 10, hub_rect.width(), 20), C.Qt.AlignCenter, "OpenCode")
        p.setPen(G.QColor(hc))
        f_mode = p.font()
        f_mode.setPointSize(7)
        f_mode.setBold(True)
        p.setFont(f_mode)
        p.drawText(C.QRectF(hub_rect.left(), hub_rect.top() + 31, hub_rect.width(), 18), C.Qt.AlignCenter, f"MODE: {self._active_mode}")

        # 4. Draw Node boxes
        for node, rect in node_rects:
            online = bool(node.get("online"))
            enabled = bool(node.get("enabled_by_user"))
            locked = online and bool(node.get("agent_online")) and not node.get("orchestrator_control_enabled", True)
            loaded = node.get("loaded_models") or []
            name = str(node.get("name") or node.get("id"))[:15]
            if not online:
                sub = "NotAvailable"
                accent = "#EF4444"
            elif not enabled or locked:
                sub = "NotEnabled"
                accent = "#F59E0B"
            elif loaded:
                sub = str(loaded[0])[:17]
                accent = "#22C55E" if node.get("current_user") else "#38BDF8"
            elif node.get("ollama_status") == "active":
                sub = "ON-(idle)"
                accent = "#38BDF8"
            else:
                sub = "ON-(invoked)"
                accent = "#64748B"
            self._draw_box(p, rect, name, sub, accent, highlighted=online and enabled and not locked and bool(loaded), offline=not online)

        # Legend at bottom
        lf = p.font()
        lf.setPointSize(7)
        lf.setBold(False)
        p.setFont(lf)
        p.setPen(G.QColor("#64748B"))
        p.drawText(
            C.QRectF(12, h - 22, w - 24, 16),
            C.Qt.AlignCenter,
            "● Active Flow   ● Online/Ready   ● NotEnabled   ● Offline",
        )
        p.end()
