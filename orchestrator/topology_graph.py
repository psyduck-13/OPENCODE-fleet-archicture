"""Slim vertical live animated Bezier topology graph for OpenCode Fleet v2 (30 FPS).

Layout (top to bottom):
  1. 3 Master endpoints stacked vertically (DeepSeek DGX, Nemotron, OpenAI GPT)
     - Alternating side routing: right -> left -> right into the TOP of OpenCode
  2. Central OpenCode hub (color-coded by active mode: PLAN / EXECUTE / ANALYZE)
  3. Worker nodes stacked vertically below OpenCode, sorted:
       online (running/loaded) -> online (invoked/idle) -> not involved -> offline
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
    ("deepseek", "DeepSeek DGX", "#38BDF8", "right"),
    ("nemotron", "Nemotron", "#91CF42", "left"),
    ("openai", "OpenAI GPT", "#A78BFA", "right"),
)


def _node_rank(node: dict[str, Any]) -> tuple[int, str]:
    online = bool(node.get("online"))
    enabled = bool(node.get("enabled_by_user"))
    locked = online and bool(node.get("agent_online")) and not node.get("orchestrator_control_enabled", True)
    loaded = bool(node.get("loaded_models"))
    ollama_up = online and node.get("ollama_status") == "active"
    name = str(node.get("name") or node.get("id")).lower()
    if online and enabled and not locked and loaded:
        return (0, name)  # Online running / loaded
    if online and enabled and not locked and ollama_up:
        return (1, name)  # Online idle
    if online and enabled and not locked:
        return (2, name)  # Online invoked (Ollama stopped)
    if online:
        return (3, name)  # Online not involved / locked
    return (4, name)      # Offline


class TopologyGraphWidget(W.QFrame):
    """Slim vertical QPainter topology viewer embedded on the right side of OrchestratorWidget."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setMinimumWidth(264)
        self.setMinimumHeight(400)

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
        self._nodes = sorted(nodes, key=_node_rank)
        self.update()

    def _draw_bezier_link(
        self,
        p: G.QPainter,
        start: C.QPointF,
        c1: C.QPointF,
        c2: C.QPointF,
        end: C.QPointF,
        color_hex: str,
        highlighted: bool,
        streaming: bool,
        online: bool,
    ) -> None:
        path = G.QPainterPath(start)
        path.cubicTo(c1, c2, end)
        col = G.QColor(color_hex)

        if not online:
            p.setPen(G.QPen(G.QColor(100, 116, 139, 75), 1.1, C.Qt.DashLine))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)
            return

        if highlighted or streaming:
            # Soft glow highlight (solid, no moving particles unless streaming)
            glow = G.QColor(col)
            glow.setAlpha(65 if streaming else 42)
            p.setPen(G.QPen(glow, 5.5 if streaming else 4.2, C.Qt.SolidLine, C.Qt.RoundCap))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)
            p.setPen(G.QPen(col, 2.1 if streaming else 1.8, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawPath(path)

            if streaming:
                p.setPen(C.Qt.NoPen)
                for k in range(3):
                    t = (self._phase + k / 3.0) % 1.0
                    pt = _bezier(start, c1, c2, end, t)
                    p.setBrush(G.QColor(255, 255, 255, 225))
                    p.drawEllipse(pt, 3.0, 3.0)
                    p.setBrush(col)
                    p.drawEllipse(pt, 2.0, 2.0)

                    t_back = (1.0 - (self._phase + (k + 0.5) / 3.0)) % 1.0
                    pt2 = _bezier(start, c1, c2, end, t_back)
                    p.setBrush(G.QColor(col.red(), col.green(), col.blue(), 190))
                    p.drawEllipse(pt2, 2.3, 2.3)
        else:
            muted = G.QColor(col)
            muted.setAlpha(95)
            p.setPen(G.QPen(muted, 1.2, C.Qt.SolidLine))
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
        bg = G.QColor("#17263A" if highlighted else ("#12151C" if offline else "#111A26"))
        border = G.QColor(accent_hex if highlighted else ("#2B2026" if offline else "#334155"))
        p.setBrush(bg)
        p.setPen(G.QPen(border, 1.7 if highlighted else 1.0))
        p.drawRoundedRect(rect, 7, 7)

        dot_col = G.QColor("#EF4444" if offline else accent_hex)
        if not highlighted and not offline:
            dot_col.setAlpha(160)
        p.setPen(C.Qt.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(C.QPointF(rect.left() + 10, rect.top() + rect.height() / 2.0), 3.5, 3.5)

        p.setPen(G.QColor("#F8FAFC" if (highlighted or not offline) else "#64748B"))
        f1 = p.font()
        f1.setPointSize(10)
        f1.setBold(True)
        p.setFont(f1)
        p.drawText(C.QRectF(rect.left() + 19, rect.top() + 1, rect.width() - 22, 18), C.Qt.AlignVCenter | C.Qt.AlignLeft, title)

        p.setPen(G.QColor("#94A3B8" if not offline else "#64748B"))
        f2 = p.font()
        f2.setPointSize(8)
        f2.setBold(False)
        p.setFont(f2)
        p.drawText(C.QRectF(rect.left() + 19, rect.top() + 17, rect.width() - 22, 15), C.Qt.AlignVCenter | C.Qt.AlignLeft, subtitle)

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)

        w = float(self.width())
        h = float(self.height())
        cx = w / 2.0

        # Header
        p.setPen(G.QColor("#94A3B8"))
        hf = p.font()
        hf.setPointSize(9)
        hf.setBold(True)
        p.setFont(hf)
        p.drawText(C.QRectF(8, 7, w - 16, 15), C.Qt.AlignCenter, "FLEET TOPOLOGY")

        # Box dimensions (slim vertical stack with side routing gutters)
        box_w = min(168.0, w - 76.0)
        box_x = cx - box_w / 2.0
        m_h = 33.0
        m_gap = 8.0
        y_cur = 28.0

        # 1. Master rects stacked top-to-bottom
        master_rects: list[tuple[str, str, str, str, C.QRectF, bool]] = []
        for mid, label, accent, side in MASTER_META:
            rect = C.QRectF(box_x, y_cur, box_w, m_h)
            master_rects.append((mid, label, accent, side, rect, mid == self._active_master))
            y_cur += m_h + m_gap

        # 2. Central OpenCode hub below Masters (space for curves entering TOP)
        hub_w = 136.0
        hub_h = 46.0
        hub_rect = C.QRectF(cx - hub_w / 2.0, y_cur + 24.0, hub_w, hub_h)
        y_nodes_start = hub_rect.bottom() + 26.0

        # 3. Worker nodes stacked vertically below OpenCode (sorted online -> invoked -> excluded -> offline)
        nodes = self._nodes or []
        n_count = max(1, len(nodes))
        avail_h = max(120.0, h - y_nodes_start - 26.0)
        n_gap = 7.0
        n_h = min(36.0, max(28.0, (avail_h - n_gap * max(0, n_count - 1)) / n_count))
        node_rects: list[tuple[dict[str, Any], C.QRectF]] = []
        ny = y_nodes_start
        for node in nodes:
            node_rects.append((node, C.QRectF(box_x, ny, box_w, n_h)))
            ny += n_h + n_gap

        # Draw MASTER -> OpenCode TOP curves (alternating RIGHT -> LEFT -> RIGHT)
        top_anchors = {
            "deepseek": C.QPointF(hub_rect.right() - 22.0, hub_rect.top()),
            "nemotron": C.QPointF(hub_rect.left() + 22.0, hub_rect.top()),
            "openai": C.QPointF(hub_rect.right() - 8.0, hub_rect.top()),
        }
        rail_left_x = 14.0
        rail_right_x = w - 14.0

        for idx, (mid, label, accent, side, rect, is_sel) in enumerate(master_rects):
            live = self._masters_live.get(mid) or {}
            is_streaming = is_sel and bool(live.get("active"))
            if side == "right":
                start = C.QPointF(rect.right(), rect.center().y())
                end = top_anchors[mid]
                rx = rail_right_x - (0.0 if mid == "openai" else 10.0)
                c1 = C.QPointF(rx, start.y())
                c2 = C.QPointF(rx, end.y() - 18.0)
            else:
                start = C.QPointF(rect.left(), rect.center().y())
                end = top_anchors[mid]
                c1 = C.QPointF(rail_left_x, start.y())
                c2 = C.QPointF(rail_left_x, end.y() - 18.0)
            self._draw_bezier_link(p, start, c1, c2, end, accent, highlighted=is_sel, streaming=is_streaming, online=True)

        # Draw OpenCode BOTTOM -> NODE curves (alternating left/right side rails)
        for idx, (node, rect) in enumerate(node_rects):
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

            use_right = (idx % 2 == 0)
            offset_step = (idx // 2) * 5.0
            if use_right:
                start = C.QPointF(hub_rect.right() - 20.0 - min(offset_step, 18.0), hub_rect.bottom())
                end = C.QPointF(rect.right(), rect.center().y())
                rx = w - 12.0 - min(offset_step, 14.0)
                c1 = C.QPointF(rx, start.y() + 18.0)
                c2 = C.QPointF(rx, end.y())
            else:
                start = C.QPointF(hub_rect.left() + 20.0 + min(offset_step, 18.0), hub_rect.bottom())
                end = C.QPointF(rect.left(), rect.center().y())
                rx = 12.0 + min(offset_step, 14.0)
                c1 = C.QPointF(rx, start.y() + 18.0)
                c2 = C.QPointF(rx, end.y())

            self._draw_bezier_link(
                p,
                start,
                c1,
                c2,
                end,
                col,
                highlighted=enabled and not locked and ollama_up,
                streaming=busy,
                online=online and enabled and not locked,
            )

        # Draw Master boxes
        for mid, label, accent, side, rect, is_sel in master_rects:
            live = self._masters_live.get(mid) or {}
            sub = f"{live['rate']:.0f} tok/s" if live.get("rate") else ("active" if is_sel else "standby")
            self._draw_box(p, rect, label, sub, accent, highlighted=is_sel, offline=False)

        # Draw central OpenCode hub
        mode_colors = {"PLAN": "#3B82F6", "EXECUTE": "#22C55E", "ANALYZE": "#A78BFA"}
        hc = mode_colors.get(self._active_mode, "#38BDF8")
        pulse = 1.8 + 2.0 * (0.5 + 0.5 * math.sin(self._phase * math.tau))
        ring_col = G.QColor(hc)
        ring_col.setAlpha(70)
        p.setBrush(C.Qt.NoBrush)
        p.setPen(G.QPen(ring_col, pulse))
        p.drawRoundedRect(hub_rect.adjusted(-2.5, -2.5, 2.5, 2.5), 11, 11)

        p.setBrush(G.QColor("#0F172A"))
        p.setPen(G.QPen(G.QColor(hc), 1.9))
        p.drawRoundedRect(hub_rect, 9, 9)
        p.setPen(G.QColor("#F8FAFC"))
        f_hub = p.font()
        f_hub.setPointSize(11)
        f_hub.setBold(True)
        p.setFont(f_hub)
        p.drawText(C.QRectF(hub_rect.left(), hub_rect.top() + 3, hub_rect.width(), 22), C.Qt.AlignCenter, "OpenCode")
        p.setPen(G.QColor(hc))
        f_mode = p.font()
        f_mode.setPointSize(9)
        f_mode.setBold(True)
        p.setFont(f_mode)
        p.drawText(C.QRectF(hub_rect.left(), hub_rect.top() + 24, hub_rect.width(), 18), C.Qt.AlignCenter, f"MODE: {self._active_mode}")

        # Draw Worker Node boxes
        for node, rect in node_rects:
            online = bool(node.get("online"))
            enabled = bool(node.get("enabled_by_user"))
            locked = online and bool(node.get("agent_online")) and not node.get("orchestrator_control_enabled", True)
            loaded = node.get("loaded_models") or []
            name = str(node.get("name") or node.get("id"))[:18]
            if not online:
                sub, accent = "NotAvailable", "#EF4444"
            elif not enabled or locked:
                sub, accent = "NotEnabled", "#F59E0B"
            elif loaded:
                sub = str(loaded[0])[:22]
                accent = "#22C55E" if node.get("current_user") else "#38BDF8"
            elif node.get("ollama_status") == "active":
                sub, accent = "ON-(idle)", "#38BDF8"
            else:
                sub, accent = "ON-(invoked)", "#64748B"
            self._draw_box(p, rect, name, sub, accent, highlighted=online and enabled and not locked and bool(loaded), offline=not online)

        # Compact legend
        lf = p.font()
        lf.setPointSize(8)
        lf.setBold(False)
        p.setFont(lf)
        p.setPen(G.QColor("#64748B"))
        p.drawText(C.QRectF(6, h - 18, w - 12, 14), C.Qt.AlignCenter, "● Running  ● Idle  ● Excluded  ● Offline")
        p.end()
