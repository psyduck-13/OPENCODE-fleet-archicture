"""Compact horizontal live animated Bezier topology graph for OpenCode Fleet v2 (30 FPS).

Stacked below the Orchestrator widget:
  LEFT   : 3 Master endpoints stacked vertically (DeepSeek DGX, Nemotron, OpenAI GPT)
  CENTER : OpenCode hub (color-coded by active mode: PLAN / EXECUTE / ANALYZE)
  RIGHT  : Online & involved Worker Nodes only (running/loaded -> idle -> invoked)

Colors:
  - Masters: neon green (#39FF14) boxes & connection lines
  - Nodes  : blue (#60A5FA) boxes & connection lines
  - Dot before each name + data-transfer animation particles use that item's unique color
  - Lines animate strictly when actively streaming/communicating
"""
from __future__ import annotations

import math
import time
from typing import Any

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W


def _bezier(p0: C.QPointF, p1: C.QPointF, p2: C.QPointF, p3: C.QPointF, t: float) -> C.QPointF:
    mt = 1.0 - t
    return C.QPointF(
        mt**3 * p0.x() + 3 * mt**2 * t * p1.x() + 3 * mt * t**2 * p2.x() + t**3 * p3.x(),
        mt**3 * p0.y() + 3 * mt**2 * t * p1.y() + 3 * mt * t**2 * p2.y() + t**3 * p3.y(),
    )


MASTER_META = (
    ("antigravity", "Antigravity", "#22D3EE"),
    ("openai", "OpenAI GPT", "#A78BFA"),
    ("nemotron", "NVIDIA", "#91CF42"),
)

NODE_COLORS = {
    "deepseek": "#38BDF8",
    "3": "#22D3EE",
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


def _fmt_tok_badge(rate: float, tokens: int = 0) -> str:
    if rate > 0:
        return f"{rate:.0f}t/s"
    if tokens > 0:
        return f"{tokens / 1000.0:.1f}k" if tokens >= 1000 else f"{tokens}t"
    return ""


def _fmt_tok_inline(rate: float, tokens: int = 0) -> str:
    parts: list[str] = []
    if rate > 0:
        parts.append(f"{rate:.0f}t/s")
    if tokens > 0:
        parts.append(f"{tokens / 1000.0:.1f}k" if tokens >= 1000 else f"{tokens}tok")
    return "·".join(parts)


def _short_model(model: str) -> str:
    """Compact model label for graph boxes (drop provider prefix / '(agy)' suffix)."""
    m = str(model or "").strip()
    if not m:
        return ""
    m = m.replace(" (agy)", "").strip()
    return m.rsplit("/", 1)[-1]


EFFORT_COLORS = {
    "low": ("#1E293B", "#94A3B8"),
    "medium": ("#1E3A5F", "#93C5FD"),
    "high": ("#3B0764", "#DDD6FE"),
    "xhigh": ("#4C1D95", "#E9D5FF"),
    "max": ("#7C2D12", "#FED7AA"),
    "thinking": ("#134E4A", "#99F6E4"),
}


def _is_involved_online(node: dict[str, Any]) -> bool:
    online = bool(node.get("online"))
    enabled = bool(node.get("enabled_by_user"))
    locked = online and bool(node.get("agent_online")) and not node.get("orchestrator_control_enabled", True)
    return online and enabled and not locked


def _node_rank(node: dict[str, Any]) -> tuple[int, str]:
    loaded = bool(node.get("loaded_models"))
    ollama_up = bool(node.get("online")) and node.get("ollama_status") == "active"
    name = str(node.get("name") or node.get("id")).lower()
    if loaded:
        return (0, name)  # Online running / loaded
    if ollama_up:
        return (1, name)  # Online idle
    return (2, name)      # Online invoked (Ollama stopped)


class TopologyGraphWidget(W.QFrame):
    """Horizontal QPainter topology viewer stacked below OrchestratorWidget."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setMinimumWidth(360)
        self.setMinimumHeight(192)
        self.setMaximumHeight(240)

        self._active_master = "deepseek"
        self._active_mode = "PLAN"
        self._masters_live: dict[str, dict[str, Any]] = {}
        self._all_nodes: list[dict[str, Any]] = []
        self._nodes: list[dict[str, Any]] = []
        self._probe_state: dict[str, dict[str, Any]] = {}
        self._phase = 0.0

        self._timer = C.QTimer(self)
        self._timer.setInterval(33)  # ~30 FPS
        self._timer.timeout.connect(self._tick)

    def _has_active_animation(self) -> bool:
        now = time.monotonic()
        if any(now <= float(v.get("until", 0.0)) for v in self._probe_state.values()):
            return True
        for mid, _label, _accent in MASTER_META:
            live = self._masters_live.get(mid) or {}
            if bool(live.get("enabled", True)) and (bool(live.get("active")) or bool(live.get("task"))):
                return True
        ds_live = self._masters_live.get("deepseek") or {}
        if bool(ds_live.get("enabled", True)) and (bool(ds_live.get("active")) or bool(ds_live.get("task"))):
            return True
        for n in self._nodes:
            if str(n.get("active_task") or "").strip():
                return True
            if bool(n.get("current_user")) and bool(n.get("loaded_models")):
                return True
        return False

    def _sync_anim_timer(self) -> None:
        if self.isVisible() and self._has_active_animation():
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_anim_timer()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _rebuild_visible_nodes(self) -> None:
        now = time.monotonic()
        active_probe_ids = {k for k, v in self._probe_state.items() if now <= float(v.get("until", 0.0))}
        shown = [
            n for n in self._all_nodes
            if _is_involved_online(n) or str(n.get("id", "")) in active_probe_ids
        ]
        self._nodes = sorted(shown, key=_node_rank)

    def set_master_probe_state(self, master_id: str, state: str, text: str = "", duration_s: float = 3.2) -> None:
        mid = str(master_id or "")
        if not mid:
            return
        key = f"master:{mid}"
        if state == "clear":
            self._probe_state.pop(key, None)
        else:
            until = time.monotonic() + (12.0 if state == "probing" else duration_s)
            self._probe_state[key] = {"state": state, "text": str(text or ""), "until": until}
        self._sync_anim_timer()
        self.update()

    def set_node_probe_state(self, node_id: str, state: str, text: str = "", duration_s: float = 3.2) -> None:
        nid = str(node_id or "")
        if not nid:
            return
        if state == "clear":
            self._probe_state.pop(nid, None)
        else:
            until = time.monotonic() + (12.0 if state == "probing" else duration_s)
            self._probe_state[nid] = {"state": state, "text": str(text or ""), "until": until}
        self._rebuild_visible_nodes()
        self._sync_anim_timer()
        self.update()

    def _active_probe(self, node_id: str) -> dict[str, Any] | None:
        st = self._probe_state.get(str(node_id or ""))
        if not st:
            return None
        if time.monotonic() > float(st.get("until", 0.0)):
            self._probe_state.pop(str(node_id or ""), None)
            return None
        return st

    def _tick(self) -> None:
        if not (self.isVisible() and self._has_active_animation()):
            self._timer.stop()
            return
        self._phase = (self._phase + 0.018) % 1.0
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
        self._all_nodes = list(nodes)
        self._rebuild_visible_nodes()
        self._sync_anim_timer()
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
        link_hex: str = NODE_LINK_HEX,
    ) -> None:
        path = G.QPainterPath(start)
        path.cubicTo(c1, c2, end)
        base_col = G.QColor(link_hex)
        part_col = G.QColor(particle_color_hex)

        if highlighted or streaming:
            glow = G.QColor(base_col)
            glow.setAlpha(60 if streaming else 40)
            p.setPen(G.QPen(glow, 5.2 if streaming else 4.0, C.Qt.SolidLine, C.Qt.RoundCap))
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)
            p.setPen(G.QPen(base_col, 2.0 if streaming else 1.7, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawPath(path)

            if streaming:
                p.setPen(C.Qt.NoPen)
                for k in range(3):
                    t = (self._phase + k / 3.0) % 1.0
                    pt = _bezier(start, c1, c2, end, t)
                    p.setBrush(G.QColor(255, 255, 255, 230))
                    p.drawEllipse(pt, 3.0, 3.0)
                    p.setBrush(part_col)
                    p.drawEllipse(pt, 2.1, 2.1)

                    t_back = (1.0 - (self._phase + (k + 0.5) / 3.0)) % 1.0
                    pt2 = _bezier(start, c1, c2, end, t_back)
                    p.setBrush(G.QColor(part_col.red(), part_col.green(), part_col.blue(), 210))
                    p.drawEllipse(pt2, 2.3, 2.3)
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
        is_master: bool = False,
        badge: str = "",
    ) -> None:
        bg = G.QColor(("#13281A" if is_master else "#162232") if highlighted else "#111A26")
        active_b = MASTER_ACTIVE_BORDER if is_master else NODE_ACTIVE_BORDER
        idle_b = MASTER_BOX_BORDER if is_master else NODE_BOX_BORDER
        border = G.QColor(active_b if highlighted else idle_b)
        p.setBrush(bg)
        p.setPen(G.QPen(border, 1.6 if highlighted else 1.0))
        p.drawRoundedRect(rect, 7, 7)

        dot_col = G.QColor(dot_hex)
        p.setPen(C.Qt.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(C.QPointF(rect.left() + 8.5, rect.top() + rect.height() / 2.0), 3.6, 3.6)

        text_w = max(20.0, rect.width() - 19.0)
        badge_w = 0.0
        if badge:
            bf = p.font()
            bf.setPointSize(7)
            bf.setBold(True)
            p.setFont(bf)
            badge_w = float(p.fontMetrics().horizontalAdvance(badge)) + 8.0
            b_rect = C.QRectF(rect.right() - badge_w - 4.0, rect.top() + 4.0, badge_w, 12.0)
            b_bg, b_fg = ("#14532D", "#86EFAC") if badge.endswith("t/s") else EFFORT_COLORS.get(badge.lower(), ("#1E293B", "#CBD5E1"))
            p.setPen(C.Qt.NoPen)
            p.setBrush(G.QColor(b_bg))
            p.drawRoundedRect(b_rect, 3, 3)
            p.setPen(G.QColor(b_fg))
            p.drawText(b_rect, C.Qt.AlignCenter, badge)
        title_w = max(20.0, text_w - (badge_w + 4.0 if badge else 0.0))
        p.setPen(G.QColor("#F8FAFC"))
        f1 = p.font()
        f1.setPointSize(10)
        f1.setBold(True)
        p.setFont(f1)
        t_elided = p.fontMetrics().elidedText(title, C.Qt.ElideRight, int(title_w))
        p.drawText(C.QRectF(rect.left() + 16, rect.top() + 1, title_w, 18), C.Qt.AlignVCenter | C.Qt.AlignLeft, t_elided)

        p.setPen(G.QColor("#94A3B8"))
        f2 = p.font()
        f2.setPointSize(8)
        f2.setBold(False)
        p.setFont(f2)
        s_elided = p.fontMetrics().elidedText(subtitle, C.Qt.ElideRight, int(text_w))
        p.drawText(C.QRectF(rect.left() + 16, rect.top() + 17, text_w, 15), C.Qt.AlignVCenter | C.Qt.AlignLeft, s_elided)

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
        p.drawText(C.QRectF(8, 6, w - 16, 15), C.Qt.AlignCenter, "ONLINE  ↔  OPENCODE  ↔  LOCAL ZEROTIER")

        # Horizontal 3-column layout: Masters (LEFT) -> OpenCode (CENTER) -> Involved Online Nodes (RIGHT)
        header_bottom = 26.0
        legend_top = h - 20.0
        inner_h = max(120.0, legend_top - header_bottom)
        cy = header_bottom + inner_h / 2.0

        pad_x = 8.0
        gap_x = 22.0
        hub_w = 108.0
        hub_h = 48.0
        side_w = max(96.0, (w - 2.0 * pad_x - hub_w - 2.0 * gap_x) / 2.0)

        left_x = pad_x
        hub_x = cx - hub_w / 2.0
        right_x = w - pad_x - side_w

        # Master boxes vertically centered on LEFT
        m_h = 34.0
        m_gap = 8.0
        masters_total_h = len(MASTER_META) * m_h + max(0, len(MASTER_META) - 1) * m_gap
        my = cy - masters_total_h / 2.0
        master_rects: list[tuple[str, str, str, C.QRectF, bool]] = []
        for mid, label, accent in MASTER_META:
            rect = C.QRectF(left_x, my, side_w, m_h)
            master_rects.append((mid, label, accent, rect, mid == self._active_master))
            my += m_h + m_gap

        # OpenCode hub in CENTER
        hub_rect = C.QRectF(hub_x, cy - hub_h / 2.0, hub_w, hub_h)

        # Online involved node boxes + DeepSeek DGX (when enabled) vertically centered on RIGHT
        nodes = list(self._nodes)
        ds_live = self._masters_live.get("deepseek") or {}
        agy_live = self._masters_live.get("antigravity") or {}
        ds_enabled = bool(ds_live.get("enabled", True))
        ds_task = str(ds_live.get("task") or "").strip() if ds_enabled else ""
        ds_actually_streaming = ds_enabled and (
            bool(ds_task) or (bool(ds_live.get("active")) and not bool(agy_live.get("active")))
        )
        if ds_enabled or bool(self._active_probe("deepseek") or self._active_probe("master:deepseek")):
            nodes.insert(0, {
                "id": "deepseek",
                "name": "DeepSeek DGX",
                "online": True,
                "enabled_by_user": ds_enabled,
                "ollama_status": "active",
                "loaded_models": ["V4.1-Flash"] if ds_actually_streaming else [],
                "current_user": "opencode" if ds_actually_streaming else "",
                "active_task": ds_task,
                "tok_s": float(ds_live.get("rate") or 0.0),
                "tokens": int(ds_live.get("tokens") or 0),
                "is_local_dgx": True,
            })
        node_rects: list[tuple[dict[str, Any], C.QRectF]] = []
        if nodes:
            n_count = len(nodes)
            n_gap = 8.0
            n_h = min(36.0, max(28.0, (inner_h - 6.0 - n_gap * max(0, n_count - 1)) / n_count))
            nodes_total_h = n_count * n_h + max(0, n_count - 1) * n_gap
            ny = cy - nodes_total_h / 2.0
            for node in nodes:
                node_rects.append((node, C.QRectF(right_x, ny, side_w, n_h)))
                ny += n_h + n_gap

        # Draw LEFT (Masters) -> CENTER (OpenCode) horizontal Bezier links
        for idx, (mid, label, accent, rect, is_sel) in enumerate(master_rects):
            live = self._masters_live.get(mid) or {}
            is_enabled = bool(live.get("enabled", True))
            mp = self._active_probe(f"master:{mid}")
            is_probing = bool(mp and mp.get("state") == "probing")
            is_active = is_enabled and (bool(live.get("active")) or bool(live.get("task")))
            is_streaming = is_active or is_probing
            link_col = "#39FF14" if (mp and mp.get("state") == "pass") else ("#F97316" if (mp and mp.get("state") == "fail") else MASTER_LINK_HEX)
            start = C.QPointF(rect.right(), rect.center().y())
            spread = (idx - (len(master_rects) - 1) / 2.0) * 11.0
            end = C.QPointF(hub_rect.left(), hub_rect.center().y() + spread)
            mid_x = (start.x() + end.x()) / 2.0
            c1 = C.QPointF(mid_x, start.y())
            c2 = C.QPointF(mid_x, end.y())
            self._draw_bezier_link(
                p, start, c1, c2, end, accent,
                highlighted=is_active or bool(mp), streaming=is_streaming,
                link_hex=link_col,
            )

        # Draw CENTER (OpenCode) -> RIGHT (Involved Online Nodes) horizontal Bezier links
        for idx, (node, rect) in enumerate(node_rects):
            nid = str(node.get("id", ""))
            ps = self._active_probe(nid) or self._active_probe(f"master:{nid}")
            is_probing = bool(ps and ps.get("state") == "probing")
            active_task = str(node.get("active_task") or "").strip()
            busy = bool(active_task) or (bool(node.get("current_user")) and bool(node.get("loaded_models"))) or is_probing
            col = "#22C55E" if (busy and not is_probing) else NODE_COLORS.get(nid, "#38BDF8")
            if ps and ps.get("state") == "pass":
                link_col = "#39FF14"
            elif ps and ps.get("state") == "fail":
                link_col = "#F97316"
            elif busy and not is_probing:
                link_col = "#22C55E"
            else:
                link_col = NODE_LINK_HEX
            spread = (idx - (len(node_rects) - 1) / 2.0) * 11.0 if len(node_rects) > 1 else 0.0
            start = C.QPointF(hub_rect.right(), hub_rect.center().y() + spread)
            end = C.QPointF(rect.left(), rect.center().y())
            mid_x = (start.x() + end.x()) / 2.0
            c1 = C.QPointF(mid_x, start.y())
            c2 = C.QPointF(mid_x, end.y())
            self._draw_bezier_link(
                p, start, c1, c2, end, col,
                highlighted=True, streaming=busy,
                link_hex=link_col,
            )

        # Draw Master boxes (LEFT)
        m_blink_on = int(self._phase * 10.0) % 2 == 0
        for mid, label, accent, rect, is_sel in master_rects:
            live = self._masters_live.get(mid) or {}
            is_enabled = bool(live.get("enabled", True))
            mp = self._active_probe(f"master:{mid}")
            is_live_active = is_enabled and (bool(live.get("active")) or bool(live.get("task")))
            model_lbl = _short_model(str(live.get("model") or ""))
            effort = str(live.get("effort") or "").strip().lower()
            effort_badge = effort.upper() if (effort and effort != "default" and is_enabled) else ""
            rate = float(live.get("rate") or 0.0)
            tokens = int(live.get("tokens") or 0)
            tok_txt = _fmt_tok_inline(rate, tokens)
            if mp:
                sub = str(mp.get("text") or mp.get("state") or "")
            elif not is_enabled:
                sub = f"disabled · {model_lbl}" if model_lbl else "disabled"
            elif live.get("task") or (mid == "antigravity" and is_live_active):
                task_lbl = str(live.get("task") or "task")
                tok_cnt = f"{tokens / 1000.0:.1f}k" if tokens >= 1000 else (f"{tokens}t" if tokens > 0 else "")
                if tok_cnt:
                    sub = f"RUN: {task_lbl} · {tok_cnt}"
                elif model_lbl:
                    sub = f"RUN: {task_lbl} · {model_lbl}"
                else:
                    sub = f"RUN: {task_lbl}"
            elif model_lbl:
                sub = f"{model_lbl} · {tok_txt}" if tok_txt else model_lbl
            else:
                sub = tok_txt if tok_txt else ("active" if is_live_active else "standby")
            pill_badge = _fmt_tok_badge(rate, tokens) if (is_live_active and rate > 0) else effort_badge
            self._draw_box(
                p, rect, label, sub, accent if is_enabled else "#64748B",
                highlighted=is_live_active or bool(mp), is_master=True, badge=pill_badge,
            )
            if mp and mp.get("state") in ("pass", "fail") and m_blink_on:
                bcol = G.QColor("#39FF14" if mp["state"] == "pass" else "#F97316")
                fill = G.QColor(bcol)
                fill.setAlpha(48)
                p.setBrush(fill)
                p.setPen(G.QPen(bcol, 2.2))
                p.drawRoundedRect(rect, 7, 7)

        # Draw central OpenCode hub (CENTER)
        mode_colors = {
            "PLAN": "#3B82F6",
            "EXECUTE": "#22C55E",
            "ANALYZE": "#A78BFA",
            "AUTO-PLAN": "#38BDF8",
            "AUTO-EXECUTE": "#22C55E",
            "AUTO-VERIFY": "#A78BFA",
        }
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
        p.drawText(C.QRectF(hub_rect.left(), hub_rect.top() + 4, hub_rect.width(), 22), C.Qt.AlignCenter, "OpenCode")
        p.setPen(G.QColor(hc))
        f_mode = p.font()
        f_mode.setPointSize(9)
        f_mode.setBold(True)
        p.setFont(f_mode)
        hub_label = self._active_mode if self._active_mode.startswith("AUTO-") else f"MODE: {self._active_mode}"
        p.drawText(C.QRectF(hub_rect.left(), hub_rect.top() + 25, hub_rect.width(), 18), C.Qt.AlignCenter, hub_label)

        # Draw Involved Online Worker Node boxes (RIGHT)
        if node_rects:
            blink_on = int(self._phase * 10.0) % 2 == 0
            for node, rect in node_rects:
                nid = str(node.get("id", ""))
                ps = self._active_probe(nid) or self._active_probe(f"master:{nid}")
                loaded = node.get("loaded_models") or []
                name = str(node.get("name") or nid)
                active_task = str(node.get("active_task") or "").strip()
                is_running = bool(active_task) or (bool(node.get("current_user")) and bool(loaded))
                dot_col = "#22C55E" if is_running else ("#FACC15" if node.get("stale") else NODE_COLORS.get(nid, "#38BDF8"))
                tok_s = float(node.get("tok_s") or 0.0)
                tokens = int(node.get("tokens") or 0)
                tok_txt = _fmt_tok_inline(tok_s, tokens)
                node_badge = _fmt_tok_badge(tok_s, tokens) if (is_running and tok_s > 0) else ""
                if ps:
                    sub = str(ps.get("text") or ps.get("state") or "")
                elif active_task:
                    mdl_txt = f" · {loaded[0]}" if loaded else ""
                    tok_cnt = f"{tokens / 1000.0:.1f}k" if tokens >= 1000 else (f"{tokens}t" if tokens > 0 else "")
                    sub = f"RUN: {active_task} · {tok_cnt}" if tok_cnt else f"RUN: {active_task}{mdl_txt}"
                elif loaded:
                    sub = f"{loaded[0]} · {tok_txt}" if tok_txt else str(loaded[0])
                elif node.get("ollama_status") == "active":
                    sub = f"ON-(idle) · {tok_txt}" if tok_txt else "ON-(idle)"
                else:
                    sub = "ON-(invoked)"
                self._draw_box(p, rect, name, sub, dot_col, highlighted=True, is_master=is_running, badge=node_badge)
                # Probe result blink overlay: neon green on pass, orange on fail/no-response
                if ps and ps.get("state") in ("pass", "fail") and blink_on:
                    bcol = G.QColor("#39FF14" if ps["state"] == "pass" else "#F97316")
                    fill = G.QColor(bcol)
                    fill.setAlpha(48)
                    p.setBrush(fill)
                    p.setPen(G.QPen(bcol, 2.2))
                    p.drawRoundedRect(rect, 7, 7)
        else:
            p.setPen(G.QColor("#64748B"))
            ef = p.font()
            ef.setPointSize(8)
            ef.setBold(False)
            p.setFont(ef)
            p.drawText(C.QRectF(right_x, cy - 16, side_w, 32), C.Qt.AlignCenter | C.Qt.TextWordWrap, "No online\ninvolved nodes")

        # Compact legend
        lf = p.font()
        lf.setPointSize(8)
        lf.setBold(False)
        p.setFont(lf)
        p.setPen(G.QColor("#64748B"))
        p.drawText(C.QRectF(6, h - 16, w - 12, 13), C.Qt.AlignCenter, "Online Endpoints  ·  OpenCode  ·  Local ZeroTier Nodes")
        p.end()
