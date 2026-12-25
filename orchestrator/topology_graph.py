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

NODE_COLORS = {
    "asus-tuf": "#22C55E",
    "lenovo-i9": "#38BDF8",
    "lenovo-i7": "#F59E0B",
    "soham-p14": "#A78BFA",
    "abdullah-p14s": "#EC4899",
}
NODE_LINK_HEX = "#60A5FA"
NODE_BOX_BORDER = "#475569"
NODE_ACTIVE_BORDER = "#60A5FA"
MASTER_LINK_HEX = "#39FF14"
MASTER_BOX_BORDER = "#2F6F31"
MASTER_ACTIVE_BORDER = "#39FF14"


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
        particle_color_hex: str,
        highlighted: bool,
        streaming: bool,
        online: bool,
        link_hex: str = NODE_LINK_HEX,
    ) -> None:
        path = G.QPainterPath(start)
        path.cubicTo(c1, c2, end)
        base_col = G.QColor(link_hex)
        part_col = G.QColor(particle_color_hex)

        if not online:
            p.setPen(G.QPen(G.QColor(100, 116, 139, 75), 1.1, C.Qt.DashLine))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)
            return

        if highlighted or streaming:
            # Uniform crisp highlight color across all involved nodes & masters
            glow = G.QColor(base_col)
            glow.setAlpha(60 if streaming else 40)
            p.setPen(G.QPen(glow, 5.2 if streaming else 4.0, C.Qt.SolidLine, C.Qt.RoundCap))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)
            p.setPen(G.QPen(base_col, 2.0 if streaming else 1.7, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawPath(path)

            if streaming:
                # Transfer animation uses the node/master's UNIQUE dot color
                p.setPen(C.Qt.NoPen)
                for k in range(3):
                    t = (self._phase + k / 3.0) % 1.0
                    pt = _bezier(start, c1, c2, end, t)
                    p.setBrush(G.QColor(255, 255, 255, 230))
                    p.drawEllipse(pt, 3.2, 3.2)
                    p.setBrush(part_col)
                    p.drawEllipse(pt, 2.2, 2.2)

                    t_back = (1.0 - (self._phase + (k + 0.5) / 3.0)) % 1.0
                    pt2 = _bezier(start, c1, c2, end, t_back)
                    p.setBrush(G.QColor(part_col.red(), part_col.green(), part_col.blue(), 210))
                    p.drawEllipse(pt2, 2.5, 2.5)
        else:
            muted = G.QColor(base_col)
            muted.setAlpha(85)
            p.setPen(G.QPen(muted, 1.2, C.Qt.SolidLine))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)

    def _draw_box(
        self,
        p: G.QPainter,
        rect: C.QRectF,
        title: str,
        subtitle: str,
        dot_hex: str,
        highlighted: bool,
        offline: bool = False,
        is_master: bool = False,
    ) -> None:
        bg = G.QColor(("#13281A" if is_master else "#162232") if highlighted else ("#12151C" if offline else "#111A26"))
        active_b = MASTER_ACTIVE_BORDER if is_master else NODE_ACTIVE_BORDER
        idle_b = MASTER_BOX_BORDER if is_master else NODE_BOX_BORDER
        border = G.QColor(active_b if highlighted else ("#2B2026" if offline else idle_b))
        p.setBrush(bg)
        p.setPen(G.QPen(border, 1.6 if highlighted else 1.0))
        p.drawRoundedRect(rect, 7, 7)

        dot_col = G.QColor("#64748B" if offline else dot_hex)
        p.setPen(C.Qt.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(C.QPointF(rect.left() + 10, rect.top() + rect.height() / 2.0), 4.0, 4.0)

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
        hub_w = 136.0
        hub_h = 46.0
        master_to_hub_gap = 24.0
        hub_to_nodes_gap = 26.0
        n_gap = 7.0

        nodes = self._nodes or []
        n_count = max(1, len(nodes))
        header_bottom = 28.0
        legend_top = h - 24.0
        inner_h = max(240.0, legend_top - header_bottom)

        masters_block_h = len(MASTER_META) * m_h + max(0, len(MASTER_META) - 1) * m_gap
        fixed_h = masters_block_h + master_to_hub_gap + hub_h + hub_to_nodes_gap
        avail_nodes_h = max(100.0, inner_h - fixed_h)
        n_h = min(36.0, max(28.0, (avail_nodes_h - n_gap * max(0, n_count - 1)) / n_count))
        nodes_block_h = n_count * n_h + max(0, n_count - 1) * n_gap
        total_graph_h = fixed_h + nodes_block_h

        # Center the ENTIRE vertical graph (Masters + OpenCode + Nodes) vertically
        y_cur = header_bottom + max(0.0, (inner_h - total_graph_h) / 2.0)

        # 1. Master rects stacked top-to-bottom
        master_rects: list[tuple[str, str, str, str, C.QRectF, bool]] = []
        for mid, label, accent, side in MASTER_META:
            rect = C.QRectF(box_x, y_cur, box_w, m_h)
            master_rects.append((mid, label, accent, side, rect, mid == self._active_master))
            y_cur += m_h + m_gap

        # 2. Central OpenCode hub below Masters (space for curves entering TOP)
        hub_rect = C.QRectF(cx - hub_w / 2.0, y_cur - m_gap + master_to_hub_gap, hub_w, hub_h)
        y_nodes_start = hub_rect.bottom() + hub_to_nodes_gap

        # 3. Worker nodes stacked vertically below OpenCode (sorted online -> invoked -> excluded -> offline)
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
            self._draw_bezier_link(
                p, start, c1, c2, end, accent,
                highlighted=is_sel, streaming=is_streaming, online=True,
                link_hex=MASTER_LINK_HEX,
            )

        # Draw OpenCode BOTTOM -> NODE curves (alternating left/right side rails)
        for idx, (node, rect) in enumerate(node_rects):
            online = bool(node.get("online"))
            enabled = bool(node.get("enabled_by_user"))
            locked = online and bool(node.get("agent_online")) and not node.get("orchestrator_control_enabled", True)
            busy = online and bool(node.get("current_user")) and bool(node.get("loaded_models"))
            col = NODE_COLORS.get(str(node.get("id", "")), "#38BDF8")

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
                highlighted=online and enabled and not locked,
                streaming=busy,
                online=online and enabled and not locked,
                link_hex=NODE_LINK_HEX,
            )

        # Draw Master boxes (neon green border/glow, unique dot color)
        for mid, label, accent, side, rect, is_sel in master_rects:
            live = self._masters_live.get(mid) or {}
            sub = f"{live['rate']:.0f} tok/s" if live.get("rate") else ("active" if is_sel else "standby")
            self._draw_box(p, rect, label, sub, accent, highlighted=is_sel, offline=False, is_master=True)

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
            dot_col = NODE_COLORS.get(str(node.get("id", "")), "#38BDF8")
            if not online:
                sub = "NotAvailable"
            elif not enabled or locked:
                sub = "NotEnabled"
            elif loaded:
                sub = str(loaded[0])[:22]
            elif node.get("ollama_status") == "active":
                sub = "ON-(idle)"
            else:
                sub = "ON-(invoked)"
            self._draw_box(p, rect, name, sub, dot_col, highlighted=online and enabled and not locked, offline=not online)

        # Compact legend
        lf = p.font()
        lf.setPointSize(8)
        lf.setBold(False)
        p.setFont(lf)
        p.setPen(G.QColor("#64748B"))
        p.drawText(C.QRectF(6, h - 18, w - 12, 14), C.Qt.AlignCenter, "● Running  ● Idle  ● Excluded  ● Offline")
        p.end()
