#!/usr/bin/env python3
"""Unified Graphical Fleet Pipeline Board — merges Assignment, Verification Gates,
Live Status, Animated Dependency Arrows, Retry Loops, and Bug Report Drawer.

Uses a native QScrollArea + custom QPainter canvas (`_PipelineCanvas`) with
in-place updated child QFrame cards (zero QGraphicsProxyWidget / scene.clear()
segfault risk, native QComboBox/QSpinBox focus & dropdown handling).
"""
from __future__ import annotations

import math
from pathlib import Path
import sys
import threading
import time
from typing import Any

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.issues import IssueStore, error_type_pill
from mcp_server.pipeline_runner import PipelineRunner, _canonical_ep_key
from mcp_server.planner import (
    DOMAIN_FOR_MCP,
    PlanStore,
    compute_phase_gate_status,
    compute_plan_counts,
    compute_task_waves,
    detect_required_mcps,
    is_archived_task,
)
from mcp_server.replanner import analyze_and_replan_task
from mcp_server.verify_report import (
    default_retry_budget,
    format_scrap_memory_for_prompt,
    load_abort_report,
    load_diagnosis_report,
    load_scrap_report,
    load_verify_report,
    read_thinking_log,
    scrap_report_md_path,
    write_abort_report,
    write_scrap_report,
)
from orchestrator.fleet_client import FleetClient
from orchestrator.state import FleetStateStore, load_json_safe
from orchestrator.task_assign_popup import ROLE_COLORS, collect_available_endpoints
from orchestrator.ui_theme import FramelessMixin, SHARED_STYLE, make_close_button

BOARD_STYLE = SHARED_STYLE

CARD_W = 272
CARD_H = 138
CARD_W_SUB = 244
CARD_H_SUB = 112
SUB_INDENT_X = 28
COL_GAP = 64
ROW_GAP = 22
COL_PAD_X = 24
HEADER_H = 44

def _lerp_hex(c1: str, c2: str, t: float) -> str:
    """Linearly interpolate between two `#RRGGBB` hex colors (`t` in [0, 1])."""
    t = max(0.0, min(1.0, float(t)))
    a = G.QColor(c1)
    b = G.QColor(c2)
    r = int(round(a.red() + (b.red() - a.red()) * t))
    g = int(round(a.green() + (b.green() - a.green()) * t))
    bl = int(round(a.blue() + (b.blue() - a.blue()) * t))
    return f"#{r:02X}{g:02X}{bl:02X}"


STATUS_COLORS: dict[str, tuple[str, str, str]] = {
    # status -> (border_hex, badge_bg, badge_fg)
    "passed": ("#22C55E", "#14532D", "#86EFAC"),
    "running": ("#38BDF8", "#0E4F6E", "#7DD3FC"),
    "verify_failed": ("#D946EF", "#581C87", "#F5D0FE"),
    "needs_input": ("#F59E0B", "#78350F", "#FDE68A"),
    "blocked_fatal": ("#DC2626", "#7F1D1D", "#FEE2E2"),
    "failed": ("#EF4444", "#7F1D1D", "#FCA5A5"),
    "aborted": ("#F97316", "#7C2D12", "#FED7AA"),
    "mcp_required": ("#F59E0B", "#78350F", "#FDE68A"),
    "paused_branch": ("#EF4444", "#7F1D1D", "#FCA5A5"),
    "redo": ("#A855F7", "#3B0764", "#DDD6FE"),
    "queued": ("#A855F7", "#3B0764", "#E9D5FF"),
    "scheduled": ("#A855F7", "#3B0764", "#E9D5FF"),
    "discarded": ("#475569", "#1E293B", "#94A3B8"),
    "superseded": ("#D97706", "#451A03", "#FCD34D"),
    "split": ("#6366F1", "#1E1B4B", "#C7D2FE"),
    "needs_review": ("#EAB308", "#422006", "#FEF08A"),
    "pending": ("#2B3B4E", "#1E293B", "#94A3B8"),
}


class _PipelineCanvas(W.QWidget):
    """Native QWidget canvas that paints animated bezier arrows behind child cards."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(C.Qt.WA_StyledBackground, True)
        self.setStyleSheet("background: #0B1118;")
        # Each edge: (QPainterPath, color_hex, animated, dashed, arrow_tip, arrow_dir_pt)
        self._edges: list[tuple[G.QPainterPath, str, bool, bool, C.QPointF | None, C.QPointF | None]] = []
        self._selected_rect: C.QRectF | None = None
        self._anim_offset = 0.0

    def set_edges(self, edges: list[tuple[G.QPainterPath, str, bool, bool, C.QPointF | None, C.QPointF | None]]) -> None:
        self._edges = edges
        self.update()

    def set_selected_rect(self, rect: C.QRectF | None) -> None:
        if rect != self._selected_rect:
            self._selected_rect = rect
            self.update()

    def advance_animation(self) -> None:
        if any(e[2] for e in self._edges):
            self._anim_offset = (self._anim_offset + 1.2) % 11.0
            self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing, True)
        p.fillRect(self.rect(), G.QColor("#0B1118"))

        # Luminous halo behind the currently selected task card
        if self._selected_rect is not None:
            for pad, alpha in ((9.0, 26), (5.5, 55), (2.5, 115)):
                glow = G.QColor("#38BDF8")
                glow.setAlpha(alpha)
                p.setPen(C.Qt.NoPen)
                p.setBrush(glow)
                p.drawRoundedRect(self._selected_rect.adjusted(-pad, -pad, pad, pad), 12 + pad * 0.4, 12 + pad * 0.4)

        for path, col_hex, animated, dashed, tip, ctrl in self._edges:
            col = G.QColor(col_hex)
            pen = G.QPen(col, 2.2 if animated else 1.7)
            pen.setCapStyle(C.Qt.RoundCap)
            if animated:
                pen.setStyle(C.Qt.CustomDashLine)
                pen.setDashPattern([6.0, 5.0])
                pen.setDashOffset(-self._anim_offset)
            elif dashed:
                pen.setStyle(C.Qt.DashLine)
            p.setPen(pen)
            p.setBrush(C.Qt.NoBrush)
            p.drawPath(path)

            if tip is not None and ctrl is not None:
                ang = math.atan2(tip.y() - ctrl.y(), tip.x() - ctrl.x())
                sz = 6.5
                p1 = C.QPointF(tip.x() - sz * math.cos(ang - 0.48), tip.y() - sz * math.sin(ang - 0.48))
                p2 = C.QPointF(tip.x() - sz * math.cos(ang + 0.48), tip.y() - sz * math.sin(ang + 0.48))
                poly = G.QPolygonF([tip, p1, p2])
                p.setPen(C.Qt.NoPen)
                p.setBrush(col)
                p.drawPolygon(poly)
        p.end()


class _RetrySpeedometerDial(W.QWidget):
    """Animated circular speedometer dial showing retry progress (`attempts / budget`)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(128)
        self._attempts = 0
        self._budget = 10
        self._status = "pending"
        self._paused = False
        self._target_ratio = 0.0
        self._display_ratio = 0.0
        self._pulse_phase = 0.0

    def set_retry_state(self, attempts: int, budget: int, status: str, paused: bool = False) -> None:
        self._attempts = max(0, int(attempts))
        self._budget = max(1, int(budget))
        self._status = str(status or "pending").lower()
        self._paused = bool(paused)
        self._target_ratio = min(1.0, self._attempts / float(self._budget))
        self.update()

    def tick(self) -> None:
        changed = False
        diff = self._target_ratio - self._display_ratio
        if abs(diff) > 0.002:
            self._display_ratio += diff * 0.22
            changed = True
        elif self._display_ratio != self._target_ratio:
            self._display_ratio = self._target_ratio
            changed = True
        if self._status in ("running", "verify_failed") and not self._paused:
            self._pulse_phase = (self._pulse_phase + 0.14) % math.tau
            changed = True
        if changed and self.isVisible():
            self.update()

    def _accent_color(self) -> tuple[str, str]:
        if self._status == "passed":
            return "#22C55E", "VERIFIED"
        if self._status == "aborted":
            return "#F97316", "ABORTED"
        if self._paused or self._status == "failed" or self._target_ratio >= 0.85:
            return "#EF4444", "MAX LIMIT"
        if self._status == "verify_failed" or self._target_ratio >= 0.50:
            return "#F59E0B", "FIXING"
        if self._status == "running":
            return "#38BDF8", "RUNNING"
        return "#6366F1", "READY"

    def paintEvent(self, event) -> None:  # type: ignore[override]
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing, True)

        # Subtle dark recessed panel behind dial
        bg_rect = C.QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setBrush(G.QColor("#0B1219"))
        p.setPen(G.QPen(G.QColor("#223042"), 1.0))
        p.drawRoundedRect(bg_rect, 8, 8)

        cx = self.width() / 2.0
        cy = self.height() * 0.53
        radius = min(self.width() * 0.34, self.height() * 0.42)
        arc_rect = C.QRectF(cx - radius, cy - radius, radius * 2.0, radius * 2.0)

        # 240-degree speedometer sweep: starts at 210 deg (bottom-left), sweeps clockwise -240 deg to -30 deg
        start_deg = 210.0
        span_deg = -240.0
        accent_hex, state_lbl = self._accent_color()
        accent = G.QColor(accent_hex)

        # Track arc
        track_pen = G.QPen(G.QColor("#1E293B"), 8.0, C.Qt.SolidLine, C.Qt.RoundCap)
        p.setPen(track_pen)
        p.setBrush(C.Qt.NoBrush)
        p.drawArc(arc_rect, int(start_deg * 16), int(span_deg * 16))

        # Tick marks around speedometer rim (0%, 25%, 50%, 75%, 100% + minor ticks)
        for i in range(13):
            frac = i / 12.0
            ang = math.radians(start_deg + span_deg * frac)
            major = (i % 3 == 0)
            r_out = radius + 6.5
            r_in = radius + (1.5 if major else 3.5)
            x1, y1 = cx + r_in * math.cos(ang), cy - r_in * math.sin(ang)
            x2, y2 = cx + r_out * math.cos(ang), cy - r_out * math.sin(ang)
            tcol = G.QColor("#64748B" if major else "#334155")
            p.setPen(G.QPen(tcol, 1.5 if major else 1.0))
            p.drawLine(C.QPointF(x1, y1), C.QPointF(x2, y2))

        # Active glowing arc
        ratio = max(0.0, min(1.0, self._display_ratio))
        if ratio > 0.004 or (self._status == "running" and not self._paused):
            vis_ratio = max(ratio, 0.06 if self._status == "running" else 0.0)
            sweep = span_deg * vis_ratio
            glow_alpha = int(55 + 35 * (0.5 + 0.5 * math.sin(self._pulse_phase))) if self._status in ("running", "verify_failed") else 45
            glow = G.QColor(accent)
            glow.setAlpha(glow_alpha)
            p.setPen(G.QPen(glow, 13.0, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawArc(arc_rect, int(start_deg * 16), int(sweep * 16))
            p.setPen(G.QPen(accent, 7.5, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawArc(arc_rect, int(start_deg * 16), int(sweep * 16))

        # Animated speedometer needle
        needle_ratio = ratio
        if self._status in ("running", "verify_failed") and not self._paused:
            needle_ratio = min(1.0, max(0.0, ratio + 0.015 * math.sin(self._pulse_phase)))
        n_ang = math.radians(start_deg + span_deg * needle_ratio)
        n_len = radius - 11.0
        tip = C.QPointF(cx + n_len * math.cos(n_ang), cy - n_len * math.sin(n_ang))
        tail = C.QPointF(cx - 7.0 * math.cos(n_ang), cy + 7.0 * math.sin(n_ang))
        p.setPen(G.QPen(G.QColor("#F8FAFC"), 2.2, C.Qt.SolidLine, C.Qt.RoundCap))
        p.drawLine(tail, tip)
        p.setPen(C.Qt.NoPen)
        p.setBrush(accent)
        p.drawEllipse(C.QPointF(cx, cy), 4.5, 4.5)
        p.setBrush(G.QColor("#F8FAFC"))
        p.drawEllipse(C.QPointF(cx, cy), 2.0, 2.0)

        # Min / Max scale labels cleanly outside bottom-left/right of arc
        sf = p.font()
        sf.setPointSize(7)
        sf.setBold(True)
        p.setFont(sf)
        p.setPen(G.QColor("#64748B"))
        p.drawText(C.QRectF(cx - radius - 26, cy + radius * 0.36, 22, 14), C.Qt.AlignRight | C.Qt.AlignVCenter, "0")
        p.drawText(C.QRectF(cx + radius + 5, cy + radius * 0.36, 26, 14), C.Qt.AlignLeft | C.Qt.AlignVCenter, str(self._budget))

        # Center readout: Attempts / Budget + Status
        vf = p.font()
        vf.setPointSize(11)
        vf.setBold(True)
        p.setFont(vf)
        p.setPen(G.QColor("#F8FAFC"))
        p.drawText(C.QRectF(cx - 48, cy + 12, 96, 18), C.Qt.AlignCenter, f"{self._attempts} / {self._budget}")

        lf = p.font()
        lf.setPointSize(7.5)
        lf.setBold(True)
        p.setFont(lf)
        p.setPen(accent)
        pct = int(round(100.0 * self._attempts / float(self._budget)))
        p.drawText(C.QRectF(cx - 80, cy + 33, 160, 15), C.Qt.AlignCenter, f"RETRIES {pct}% · {state_lbl}")
        p.end()


class _TaskCard(W.QFrame):
    """Persistent native card widget updated in-place (never destroyed during live refresh)."""

    def __init__(
        self,
        tid: str,
        on_select,
        on_assign,
        on_retry,
        on_priority=None,
        on_open_scrap=None,
        parent=None,
    ):
        super().__init__(parent)
        self.tid = tid
        self._on_select = on_select
        self._on_assign = on_assign
        self._on_retry = on_retry
        self._on_priority = on_priority or (lambda _tid, _val: None)
        self._on_open_scrap = on_open_scrap or (lambda _tid: None)
        self._ep_ids: list[str] = []
        self._last_status_seen = ""
        self._pass_blend = 1.0
        self._style_state: tuple[str, float, bool] = ("pending", 0.0, False)

        self.setObjectName("pcard")
        self.setFixedSize(CARD_W, CARD_H)
        cl = W.QVBoxLayout(self)
        cl.setContentsMargins(9, 7, 9, 7)
        cl.setSpacing(4)

        # Row 1: ID + title + status badge
        r1 = W.QHBoxLayout()
        r1.setSpacing(4)
        self.title_lbl = W.QLabel(tid)
        self.title_lbl.setStyleSheet("font-weight: 700; font-size: 10.5px; color: #F8FAFC; border: 0; background: transparent;")
        self.title_lbl.setCursor(C.Qt.PointingHandCursor)
        self.status_badge = W.QLabel("PENDING")
        self.status_badge.setFixedHeight(20)
        self.status_badge.setAlignment(C.Qt.AlignCenter)
        r1.addWidget(self.title_lbl, 1)
        r1.addWidget(self.status_badge)
        cl.addLayout(r1)

        # Row 2: Role + MCP badges + bug count + Report button
        r2 = W.QHBoxLayout()
        r2.setSpacing(4)
        self.role_badge = W.QLabel("CODING")
        self.role_badge.setFixedHeight(17)
        self.role_badge.setAlignment(C.Qt.AlignCenter)
        r2.addWidget(self.role_badge)

        self.mcp_badges: list[W.QLabel] = []
        for _ in range(2):
            mb = W.QLabel("")
            mb.setFixedHeight(17)
            mb.setAlignment(C.Qt.AlignCenter)
            mb.hide()
            r2.addWidget(mb)
            self.mcp_badges.append(mb)

        self.bug_badge = W.QLabel("")
        self.bug_badge.setFixedHeight(17)
        self.bug_badge.setAlignment(C.Qt.AlignCenter)
        self.bug_badge.setStyleSheet(
            "background: #7F1D1D; color: #FCA5A5; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
        )
        self.bug_badge.hide()
        r2.addWidget(self.bug_badge)

        self.scrap_badge = W.QPushButton("")
        self.scrap_badge.setFixedHeight(17)
        self.scrap_badge.setCursor(C.Qt.PointingHandCursor)
        self.scrap_badge.setStyleSheet(
            "QPushButton { background: #3B0764; color: #DDD6FE; border-radius: 4px; padding: 0 5px; font-size: 7.5px; font-weight: 700; border: 0; }"
            "QPushButton:hover { background: #581C87; color: #FFFFFF; }"
        )
        self.scrap_badge.setToolTip("Click to view Max-Retried-Failed post-mortem report & history")
        self.scrap_badge.clicked.connect(lambda _=False: self._on_open_scrap(self.tid))
        self.scrap_badge.hide()
        r2.addWidget(self.scrap_badge)

        self.series_badge = W.QLabel("")
        self.series_badge.setFixedHeight(17)
        self.series_badge.setAlignment(C.Qt.AlignCenter)
        self.series_badge.setStyleSheet(
            "background: #312E81; color: #C7D2FE; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
        )
        self.series_badge.setToolTip("Same-endpoint series queue position (runs in order, never fails while waiting)")
        self.series_badge.hide()
        r2.addWidget(self.series_badge)

        self.diag_badge = W.QLabel("")
        self.diag_badge.setFixedHeight(17)
        self.diag_badge.setAlignment(C.Qt.AlignCenter)
        self.diag_badge.setStyleSheet(
            "background: #78350F; color: #FDE68A; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
        )
        self.diag_badge.hide()
        r2.addWidget(self.diag_badge)

        self.err_type_badge = W.QLabel("")
        self.err_type_badge.setFixedHeight(17)
        self.err_type_badge.setAlignment(C.Qt.AlignCenter)
        self.err_type_badge.hide()
        r2.addWidget(self.err_type_badge)

        self.lineage_badge = W.QLabel("")
        self.lineage_badge.setFixedHeight(17)
        self.lineage_badge.setAlignment(C.Qt.AlignCenter)
        self.lineage_badge.hide()
        r2.addWidget(self.lineage_badge)

        r2.addStretch(1)
        self.insp_btn = W.QPushButton("Report")
        self.insp_btn.setFixedHeight(19)
        self.insp_btn.setStyleSheet(
            "QPushButton { background: #1E293B; border: 1px solid #334155; color: #E2E8F0; border-radius: 4px; padding: 0 7px; font-size: 8.5px; font-weight: 700; }"
            "QPushButton:hover { background: #2A3A4F; border-color: #60A5FA; }"
        )
        self.insp_btn.clicked.connect(lambda _=False: self._on_select(self.tid))
        r2.addWidget(self.insp_btn)
        cl.addLayout(r2)

        # Row 3: Inline worker endpoint dropdown + Priority spinbox (when sharing endpoint in series)
        r3 = W.QHBoxLayout()
        r3.setSpacing(4)
        self.ep_combo = W.QComboBox()
        self.ep_combo.setFixedHeight(24)
        self.ep_combo.setStyleSheet(
            "QComboBox { background: #0B1219; border: 1px solid #334155; border-radius: 5px; padding: 2px 6px; color: #F8FAFC; font-size: 9.5px; font-weight: 700; }"
            "QComboBox:hover { border-color: #60A5FA; }"
            "QComboBox QAbstractItemView { background: #0F172A; color: #F8FAFC; selection-background-color: #2563EB; border: 1px solid #475569; }"
        )
        self.ep_combo.currentIndexChanged.connect(self._handle_combo_changed)
        r3.addWidget(self.ep_combo, 1)

        self.prio_spin = W.QSpinBox()
        self.prio_spin.setRange(1, 99)
        self.prio_spin.setPrefix("P")
        self.prio_spin.setFixedSize(50, 24)
        self.prio_spin.setToolTip("Series priority on shared endpoint (P1 runs 1st, P2 runs 2nd, ...)")
        self.prio_spin.setStyleSheet(
            "QSpinBox { background: #1E1B4B; border: 1px solid #6366F1; border-radius: 5px; color: #E0E7FF; font-size: 9px; font-weight: 700; padding: 0 3px; }"
        )
        self.prio_spin.valueChanged.connect(self._handle_prio_changed)
        self.prio_spin.hide()
        r3.addWidget(self.prio_spin)
        cl.addLayout(r3)

        # Row 4: Paired check status + editable retry budget
        r4 = W.QHBoxLayout()
        r4.setSpacing(6)
        self.gate_lbl = W.QLabel("No linked check")
        r4.addWidget(self.gate_lbl, 1)

        rlbl = W.QLabel("Retries:")
        rlbl.setStyleSheet("font-size: 8px; color: #94A3B8; border: 0; background: transparent;")
        self.retry_spin = W.QSpinBox()
        self.retry_spin.setRange(0, 50)
        self.retry_spin.setFixedSize(46, 20)
        self.retry_spin.setStyleSheet(
            "QSpinBox { background: #0B1219; border: 1px solid #334155; border-radius: 4px; color: #F8FAFC; font-size: 9px; padding: 0 2px; }"
        )
        self.retry_spin.valueChanged.connect(self._handle_spin_changed)
        r4.addWidget(rlbl)
        r4.addWidget(self.retry_spin)
        cl.addLayout(r4)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        super().mousePressEvent(event)
        self._on_select(self.tid)

    def _handle_combo_changed(self, _idx: int) -> None:
        self._on_assign(self.tid, str(self.ep_combo.currentData() or ""))

    def _handle_spin_changed(self, val: int) -> None:
        self._on_retry(self.tid, int(val))

    def _handle_prio_changed(self, val: int) -> None:
        self._on_priority(self.tid, int(val))

    def _apply_card_gradient(self, mode: str, ratio: float, selected: bool) -> None:
        """Apply smooth status gradient (Blue=ongoing, Purple=next scheduled,
        Purple->Red gradient on failed attempts, Purple->Green gradient on pass)
        plus luminous highlight when selected.
        """
        self._style_state = (mode, ratio, selected)
        new_key = (mode, round(float(ratio), 2), bool(selected))
        if getattr(self, "_last_grad_key", None) == new_key:
            return
        self._last_grad_key = new_key
        if mode == "running":
            border_hex = "#38BDF8"
            g_start, g_end = ("#10304F", "#0F1D2E") if selected else ("#0C233A", "#111923")
        elif mode == "archived":
            border_hex = "#475569"
            g_start, g_end = ("#1A222D", "#121720") if selected else ("#121720", "#0E131B")
        elif mode == "superseded":
            border_hex = "#B45309"
            g_start, g_end = ("#231A10", "#141418") if selected else ("#1B150E", "#111317")
        elif mode == "split":
            border_hex = "#6366F1"
            g_start, g_end = ("#1B1C38", "#121521") if selected else ("#15162B", "#0F121D")
        elif mode == "needs_review":
            border_hex = "#EAB308"
            g_start, g_end = ("#282312", "#141D18") if selected else ("#1F1C10", "#111A16")
        elif mode == "redo":
            border_hex = "#A855F7"
            g_start, g_end = ("#321857", "#191529") if selected else ("#251340", "#141322")
        elif mode == "scheduled":
            border_hex = "#A855F7"
            g_start, g_end = ("#2D1650", "#16182A") if selected else ("#21123B", "#111923")
        elif mode == "fail_grad":
            # Gradual shift from Purple (#A855F7) -> Crimson Red (#EF4444) as retries accumulate
            border_hex = _lerp_hex("#A855F7", "#EF4444", ratio)
            g_start = _lerp_hex("#271440", "#3F121A", ratio)
            g_end = _lerp_hex("#161524", "#1F1218", ratio)
        elif mode == "pass_grad":
            # Smooth transition from Purple (#A855F7) -> Emerald Green (#22C55E)
            border_hex = _lerp_hex("#A855F7", "#22C55E", ratio)
            g_start = _lerp_hex("#251440", "#0E2D1E", ratio)
            g_end = _lerp_hex("#141826", "#111D18", ratio)
        else:
            border_hex = "#60A5FA" if selected else "#2B3B4E"
            g_start, g_end = ("#162232", "#111923") if selected else ("#121A24", "#111923")

        bw = "2.4px" if selected else "1.6px"
        final_border = "#F8FAFC" if (selected and mode == "pending") else border_hex
        self.setStyleSheet(
            f"QFrame#pcard {{ "
            f"background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {g_start}, stop:1 {g_end}); "
            f"border: {bw} solid {final_border}; border-radius: 9px; }}"
        )

    def tick_visual(self) -> None:
        if self._style_state[0] == "pass_grad" and self._pass_blend < 1.0:
            self._pass_blend = min(1.0, self._pass_blend + 0.08)
            self._apply_card_gradient("pass_grad", self._pass_blend, self._style_state[2])

    def update_state(
        self,
        task: dict[str, Any],
        ep_choices: list[tuple[str, str]],
        enabled_domains: dict[str, bool],
        linked_checks: list[dict[str, Any]],
        selected: bool,
        series_info: tuple[int, int, bool] | None = None,
        is_next_scheduled: bool = False,
    ) -> None:
        st_raw = str(task.get("status") or "pending").lower()
        is_paused = bool(task.get("paused_branch"))
        is_queued = bool(series_info and series_info[0] > 1 and st_raw == "pending" and not is_paused)
        st_key = "paused_branch" if is_paused else ("queued" if is_queued else ("scheduled" if (is_next_scheduled and st_raw == "pending") else st_raw))
        border_hex, bg_hex, fg_hex = STATUS_COLORS.get(st_key, STATUS_COLORS["pending"])
        attempts = int(task.get("attempts") or 0)
        rb = int(
            task.get("retry_budget")
            if task.get("retry_budget") is not None
            else default_retry_budget(str(task.get("complexity") or "medium"))
        )
        bug_cnt = int(task.get("bug_count") or 0)

        if st_raw == "discarded":
            badge_txt = "DISCARDED"
        elif st_raw == "superseded":
            badge_txt = "REPLACED"
        elif st_raw == "split":
            badge_txt = f"SPLIT ×{len(task.get('split_into') or [])}"
        elif st_raw == "redo":
            badge_txt = "REDO"
        elif st_raw == "needs_input":
            badge_txt = "NEEDS INPUT"
        elif st_raw == "blocked_fatal":
            badge_txt = "FATAL"
        elif is_paused and st_raw == "mcp_required":
            badge_txt = "MCP OFF"
        elif st_raw == "aborted":
            badge_txt = f"ABORTED #{attempts}/{rb}" if attempts > 0 else "ABORTED"
        elif st_raw == "passed":
            badge_txt = f"VERIFIED #{attempts}" if attempts > 0 else "VERIFIED"
        elif st_raw == "running":
            badge_txt = f"RUN #{max(1, attempts)}/{rb}"
        elif st_raw == "verify_failed":
            badge_txt = f"FIX #{attempts}/{rb}"
        elif st_raw == "failed" or is_paused:
            badge_txt = f"MAX FAIL #{attempts}/{rb}" if attempts > 0 else "FAILED"
        elif is_queued and series_info is not None:
            badge_txt = f"QUEUED #{series_info[0]}/{series_info[1]}"
        elif is_next_scheduled and st_raw == "pending":
            badge_txt = "NEXT UP"
        else:
            badge_txt = f"{st_raw.upper()} #{attempts}" if attempts > 0 else st_raw.upper()

        # Trigger smooth Purple -> Green transition when a task newly passes
        if st_raw == "passed" and self._last_status_seen and self._last_status_seen != "passed":
            self._pass_blend = 0.0
        self._last_status_seen = st_raw

        is_sub = bool(task.get("is_subtask"))
        target_w, target_h = (CARD_W_SUB, CARD_H_SUB) if is_sub else (CARD_W, CARD_H)
        if self.width() != target_w or self.height() != target_h:
            self.setFixedSize(target_w, target_h)

        is_archived = is_archived_task(task)
        has_review = bool(task.get("needs_review")) and st_raw == "passed"
        if st_raw == "discarded":
            self._apply_card_gradient("archived", 1.0, selected)
        elif st_raw == "superseded":
            self._apply_card_gradient("superseded", 1.0, selected)
        elif st_raw == "split":
            self._apply_card_gradient("split", 1.0, selected)
        elif st_raw == "redo":
            self._apply_card_gradient("redo", 1.0, selected)
        elif has_review:
            self._apply_card_gradient("needs_review", 1.0, selected)
        elif st_raw == "passed":
            self._apply_card_gradient("pass_grad", self._pass_blend, selected)
        elif st_raw == "running":
            self._apply_card_gradient("running", 1.0, selected)
        elif st_raw in ("verify_failed", "failed", "aborted") or is_paused:
            fail_ratio = 1.0 if (st_raw == "failed" or is_paused) else min(1.0, max(0.25, attempts / float(max(1, rb))))
            bg_hex = _lerp_hex("#3B0764", "#7F1D1D", fail_ratio)
            fg_hex = _lerp_hex("#E9D5FF", "#FCA5A5", fail_ratio)
            self._apply_card_gradient("fail_grad", fail_ratio, selected)
        elif is_queued or is_next_scheduled:
            self._apply_card_gradient("scheduled", 1.0, selected)
        else:
            self._apply_card_gradient("pending", 0.0, selected)

        # Strikethrough muted title for discarded/superseded/split history boxes
        fnt = self.title_lbl.font()
        fnt.setStrikeOut(is_archived)
        self.title_lbl.setFont(fnt)
        t_col = "#94A3B8" if is_archived else "#F8FAFC"
        self.title_lbl.setStyleSheet(f"font-weight: 700; font-size: {'9.5px' if is_sub else '10.5px'}; color: {t_col}; border: 0; background: transparent;")
        self.title_lbl.setText(f"{self.tid}  {str(task.get('title') or self.tid)[:18 if is_sub else 20]}")
        self.title_lbl.setToolTip(f"{self.tid} — {task.get('title', '')}")

        # Disable assigning archived boxes
        self.ep_combo.setEnabled(not is_archived)

        # Lineage / diff badge
        ch_type = str(task.get("change_type") or "").strip().lower()
        l_info: tuple[str, str, str, str] | None = None
        if has_review:
            l_info = ("REVIEW", "#713F12", "#FEF08A", str(task.get("review_reason") or "Upstream task modified — review if rerun needed"))
        elif task.get("change_diff"):
            n_d = len(task.get("change_diff") or [])
            l_info = (f"CHANGED ({n_d})", "#78350F", "#FDE68A", f"{n_d} field(s) modified in rev {task.get('edited_in_rev', '?')} — click to inspect diff")
        elif ch_type == "added":
            l_info = ("ADDED", "#0C4A6E", "#7DD3FC", f"Added in rev {task.get('added_in_rev', '?')}")
        elif ch_type == "replacement":
            rep_src = ", ".join(task.get("replaces") or [str(task.get("replan_source_task") or "")])
            l_info = ("NEW REPL", "#7C2D12", "#FED7AA", f"Replaces: {rep_src}")
        elif is_sub:
            l_info = ("SUBTASK", "#312E81", "#C7D2FE", f"Subtask of parent '{task.get('parent_task_id', '')}'")
        if l_info is not None:
            ltxt, lbg, lfg, ltip = l_info
            self.lineage_badge.setText(ltxt)
            lkey = (ltxt, lbg, lfg)
            if getattr(self, "_last_lineage_pill", None) != lkey:
                self._last_lineage_pill = lkey
                self.lineage_badge.setStyleSheet(
                    f"background: {lbg}; color: {lfg}; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
                )
            self.lineage_badge.setToolTip(ltip)
            self.lineage_badge.show()
        else:
            self.lineage_badge.hide()

        self.status_badge.setText(badge_txt)
        badge_key = (bg_hex, fg_hex)
        if getattr(self, "_last_status_style", None) != badge_key:
            self._last_status_style = badge_key
            self.status_badge.setStyleSheet(
                f"background: {bg_hex}; color: {fg_hex}; border-radius: 4px; padding: 1px 6px; font-size: 8px; font-weight: 700; border: 0;"
            )

        role = str(task.get("role") or "coding").lower()
        rbg, rfg = ROLE_COLORS.get(role, ("#1E293B", "#CBD5E1"))
        self.role_badge.setText(role.upper())
        role_key = (rbg, rfg)
        if getattr(self, "_last_role_style", None) != role_key:
            self._last_role_style = role_key
            self.role_badge.setStyleSheet(
                f"background: {rbg}; color: {rfg}; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
            )

        req_mcps = detect_required_mcps(task)
        mcp_styles: list[bool] = getattr(self, "_last_mcp_styles", [None, None])
        for idx, mb in enumerate(self.mcp_badges):
            if idx < len(req_mcps):
                m = req_mcps[idx]
                m_on = bool(enabled_domains.get(DOMAIN_FOR_MCP.get(m, m), False))
                mb.setText(f"MCP:{m} {'✓' if m_on else '✕'}")
                if idx >= len(mcp_styles) or mcp_styles[idx] != m_on:
                    mb.setStyleSheet(
                        f"background: {'#14532D' if m_on else '#78350F'}; "
                        f"color: {'#86EFAC' if m_on else '#FDE68A'}; "
                        "border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
                    )
                    if idx < len(mcp_styles):
                        mcp_styles[idx] = m_on
                mb.show()
            else:
                mb.hide()
        self._last_mcp_styles = mcp_styles

        if bug_cnt > 0:
            self.bug_badge.setText(f"{bug_cnt} bug{'s' if bug_cnt != 1 else ''}")
            self.bug_badge.show()
        else:
            self.bug_badge.hide()

        scrap_cnt = int(task.get("scrap_count") or 0)
        if scrap_cnt > 0:
            self.scrap_badge.setText(f"MEM ×{scrap_cnt}")
            self.scrap_badge.show()
        else:
            self.scrap_badge.hide()

        if series_info is not None and st_raw != "passed":
            qpos, qtot, _busy = series_info
            self.series_badge.setText(f"S#{qpos}/{qtot}")
            self.series_badge.show()
            prio_val = int(task.get("priority") or qpos)
            if not self.prio_spin.hasFocus() and self.prio_spin.value() != prio_val:
                self.prio_spin.blockSignals(True)
                self.prio_spin.setValue(max(1, min(99, prio_val)))
                self.prio_spin.blockSignals(False)
            self.prio_spin.show()
        else:
            self.series_badge.hide()
            self.prio_spin.hide()

        diag_alert = str(task.get("diagnosis_alert") or "").strip()
        ctx_warn = str(task.get("context_warning") or "").strip()
        open_iss_cnt = int(task.get("open_issue_count") or 0)
        if open_iss_cnt > 0 and st_raw != "passed":
            self.diag_badge.setText(f"📌 {open_iss_cnt} ISS")
            self.diag_badge.setStyleSheet(
                "background: #78350F; color: #FDE68A; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
            )
            self.diag_badge.setToolTip(f"{open_iss_cnt} open worker/analyzer issue(s) — click card → Issues tab to resolve & resume.")
            self.diag_badge.show()
        elif diag_alert and st_raw != "passed":
            self.diag_badge.setText(diag_alert.split("—", 1)[0].strip()[:14])
            self.diag_badge.setStyleSheet(
                "background: #78350F; color: #FDE68A; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
            )
            self.diag_badge.setToolTip(
                f"{diag_alert}\n{task.get('diagnosis_summary', '')}\nClick card to view AI Root-Cause Diagnosis & Issues/Edit Prompt."
            )
            self.diag_badge.show()
        elif ctx_warn and st_raw != "passed":
            self.diag_badge.setText("⚠ CTX")
            self.diag_badge.setStyleSheet(
                "background: #78350F; color: #FDE68A; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
            )
            self.diag_badge.setToolTip(ctx_warn)
            self.diag_badge.show()
        elif bool(task.get("auto_replanned")):
            rd = int(task.get("replan_depth") or 1)
            self.diag_badge.setText(f"AUTO-R{rd}")
            self.diag_badge.setStyleSheet(
                "background: #1E3A8A; color: #BFDBFE; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
            )
            self.diag_badge.setToolTip(
                f"Autonomously replanned (generation {rd})\nReason: {task.get('auto_replan_reason', '')}\nBy: {task.get('replan_by', '')}"
            )
            self.diag_badge.show()
        else:
            self.diag_badge.hide()

        err_type = str(task.get("error_type") or "").strip().upper()
        if err_type and st_raw != "passed":
            ptxt, pbg, pfg = error_type_pill(err_type)
            self.err_type_badge.setText(ptxt)
            ekey = (ptxt, pbg, pfg)
            if getattr(self, "_last_err_pill", None) != ekey:
                self._last_err_pill = ekey
                self.err_type_badge.setStyleSheet(
                    f"background: {pbg}; color: {pfg}; border-radius: 4px; padding: 1px 5px; font-size: 7.5px; font-weight: 700; border: 0;"
                )
            self.err_type_badge.setToolTip(f"Error/blocker type: {err_type}")
            self.err_type_badge.show()
        else:
            self.err_type_badge.hide()

        # Update endpoint combo safely without disrupting an open popup menu
        new_ids = [eid for eid, _lbl in ep_choices]
        cur_ep = (task.get("assigned_endpoints") or [""])[0]
        if not self.ep_combo.view().isVisible():
            # Keep an offline/legacy assigned endpoint visible without rebuilding every refresh
            want_ids = list(new_ids) + ([cur_ep] if cur_ep and cur_ep not in new_ids else [])
            self.ep_combo.blockSignals(True)
            if want_ids != self._ep_ids:
                self._ep_ids = want_ids
                self.ep_combo.clear()
                for eid, elbl in ep_choices:
                    self.ep_combo.addItem(elbl, eid)
                if cur_ep and cur_ep not in new_ids:
                    self.ep_combo.addItem(f"{cur_ep} (offline)", cur_ep)
            idx = self._ep_ids.index(cur_ep) if cur_ep in self._ep_ids else 0
            if self.ep_combo.currentIndex() != idx:
                self.ep_combo.setCurrentIndex(idx)
            self.ep_combo.blockSignals(False)

        stage_txt = str(task.get("stage") or "").strip()
        started_ts = float(task.get("started_at") or 0.0)
        elapsed_suffix = ""
        if st_raw == "running" and started_ts > 0:
            el_s = max(0, int(time.time() - started_ts))
            elapsed_suffix = f" · {el_s // 60}m{el_s % 60:02d}s" if el_s >= 60 else f" · {el_s}s"
        if stage_txt and st_raw in ("running", "needs_input", "blocked_fatal"):
            chk_lbl = f"{stage_txt[:24]}{elapsed_suffix}"
            chk_col = "#7DD3FC" if st_raw == "running" else ("#FDE68A" if st_raw == "needs_input" else "#FCA5A5")
        elif linked_checks:
            c_sts = [str(c.get("status") or "pending").lower() for c in linked_checks]
            if st_raw in ("pending", "running") and not all(s == "passed" for s in c_sts):
                chk_lbl, chk_col = f"Gate: WAIT ({self.tid})", "#94A3B8"
            elif all(s == "passed" for s in c_sts):
                chk_lbl, chk_col = f"✓ {len(linked_checks)} check OK", "#86EFAC"
            elif any(s == "failed" for s in c_sts):
                chk_lbl, chk_col = "✕ Gate FAILED", "#FCA5A5"
            else:
                chk_lbl, chk_col = f"Gate: {len(linked_checks)} check", "#94A3B8"
        else:
            chk_lbl, chk_col = "No linked check", "#64748B"
        self.gate_lbl.setText(chk_lbl)
        self.gate_lbl.setStyleSheet(
            f"font-size: 8.5px; color: {chk_col}; font-weight: 700; border: 0; background: transparent;"
        )

        if not self.retry_spin.hasFocus() and self.retry_spin.value() != rb:
            self.retry_spin.blockSignals(True)
            self.retry_spin.setValue(rb)
            self.retry_spin.blockSignals(False)


class PipelineBoardWindow(FramelessMixin, W.QWidget):
    """Single unified graphical board for Planning, Assignment, Execution & Verification."""

    def __init__(
        self,
        store: FleetStateStore | None = None,
        client: FleetClient | None = None,
        plan_path: str | Path = "",
        endpoints: list[dict[str, str]] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.store = store or FleetStateStore()
        self.client = client or FleetClient(state_store=self.store)
        self._explicit_plan = str(plan_path or "")
        self._explicit_endpoints = endpoints is not None
        self._endpoints = endpoints if endpoints is not None else collect_available_endpoints(self.client)
        self._runner: PipelineRunner | None = None
        self._runner_ws = ""
        self._selected_tid = ""
        self._last_sig = ""
        self._current_plan_path = ""
        self._prompted_mcp_tasks: set[str] = set()
        self._prompted_replan_tasks: set[str] = set()
        self._show_history = True
        self._card_widgets: dict[str, _TaskCard] = {}
        self._hdr_widgets: dict[str, tuple[W.QFrame, W.QLabel, W.QLabel]] = {}

        self.setWindowTitle("Fleet-Control — Pipeline Board")
        self.init_frameless(on_top=True)
        self.resize(1180, 680)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        root = W.QVBoxLayout(shell)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # Header Toolbar
        hdr = W.QHBoxLayout()
        hdr.setSpacing(8)
        tbox = W.QVBoxLayout()
        tbox.setSpacing(1)
        self.title_lbl = W.QLabel("Pipeline Board")
        self.title_lbl.setObjectName("title")
        self.sub_lbl = W.QLabel("No active plan loaded.")
        self.sub_lbl.setObjectName("subtitle")
        tbox.addWidget(self.title_lbl)
        tbox.addWidget(self.sub_lbl)
        hdr.addLayout(tbox, 1)

        self.session_combo = W.QComboBox()
        self.session_combo.setMinimumWidth(200)
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        hdr.addWidget(self.session_combo)

        self.start_btn = W.QPushButton("▶ Start")
        self.start_btn.setObjectName("primary")
        self.start_btn.clicked.connect(self._start_or_resume)
        self.pause_btn = W.QPushButton("⏸ Pause")
        self.pause_btn.clicked.connect(self._pause_pipeline)
        self.stop_btn = W.QPushButton("⏹ Stop")
        self.stop_btn.clicked.connect(self._stop_pipeline)
        ref_btn = W.QPushButton("↻")
        ref_btn.setToolTip("Refresh Board & Endpoints")
        ref_btn.clicked.connect(lambda: self.refresh(force=True))

        hdr.addWidget(self.start_btn)
        hdr.addWidget(self.pause_btn)
        hdr.addWidget(self.stop_btn)
        hdr.addWidget(ref_btn)
        hdr.addWidget(make_close_button(self))
        root.addLayout(hdr)

        # Overall Progress Bar
        self.overall_bar = W.QProgressBar()
        self.overall_bar.setRange(0, 100)
        self.overall_bar.setValue(0)
        self.overall_bar.setFormat("Pipeline: %p%")
        root.addWidget(self.overall_bar)

        # Configurable Autonomy & Planning Analysis Strip (live-saved to FleetStateStore)
        auto_bar = W.QFrame()
        auto_bar.setStyleSheet(
            "QFrame { background: #101924; border: 1px solid #223042; border-radius: 6px; }"
            "QLabel { border: 0; background: transparent; color: #94A3B8; font-size: 9px; font-weight: 700; }"
        )
        al = W.QHBoxLayout(auto_bar)
        al.setContentsMargins(8, 4, 8, 4)
        al.setSpacing(8)
        st_init = self.store.read()

        self.auto_replan_btn = W.QPushButton()
        self.auto_replan_btn.setCheckable(True)
        self.auto_replan_btn.setChecked(bool(st_init.get("auto_replan_enabled", True)))
        self._style_auto_replan_btn(self.auto_replan_btn.isChecked())
        self.auto_replan_btn.setToolTip("Automatically diagnose, replan, reroute, and continue failed tasks without popups")
        self.auto_replan_btn.clicked.connect(self._on_auto_replan_toggled)
        al.addWidget(self.auto_replan_btn)

        al.addWidget(W.QLabel("Infra×:"))
        self.infra_thresh_spin = W.QSpinBox()
        self.infra_thresh_spin.setRange(1, 10)
        self.infra_thresh_spin.setValue(int(st_init.get("infra_diag_threshold") or 2))
        self.infra_thresh_spin.setFixedWidth(44)
        self.infra_thresh_spin.setToolTip("Trigger diagnosis / auto-replan after N consecutive infra/timeout/missing-file failures")
        self.infra_thresh_spin.valueChanged.connect(lambda v: self.store.update(infra_diag_threshold=int(v)))
        al.addWidget(self.infra_thresh_spin)

        al.addWidget(W.QLabel("Same-Err×:"))
        self.same_thresh_spin = W.QSpinBox()
        self.same_thresh_spin.setRange(2, 20)
        self.same_thresh_spin.setValue(int(st_init.get("same_error_diag_threshold") or 5))
        self.same_thresh_spin.setFixedWidth(44)
        self.same_thresh_spin.setToolTip("Trigger diagnosis / auto-replan after N consecutive identical code/verification errors")
        self.same_thresh_spin.valueChanged.connect(lambda v: self.store.update(same_error_diag_threshold=int(v)))
        al.addWidget(self.same_thresh_spin)

        al.addWidget(W.QLabel("Max Replans:"))
        self.max_replan_spin = W.QSpinBox()
        self.max_replan_spin.setRange(0, 5)
        self.max_replan_spin.setValue(int(st_init.get("max_auto_replan_depth") if st_init.get("max_auto_replan_depth") is not None else 2))
        self.max_replan_spin.setFixedWidth(44)
        self.max_replan_spin.setToolTip("Maximum autonomous replan generations per original task (e.g. t5 -> t5a -> t5aa)")
        self.max_replan_spin.valueChanged.connect(lambda v: self.store.update(max_auto_replan_depth=int(v)))
        al.addWidget(self.max_replan_spin)

        al.addWidget(W.QLabel("Replan AI:"))
        self.replan_ai_combo = W.QComboBox()
        self.replan_ai_combo.setMinimumWidth(190)
        self.replan_ai_combo.setToolTip("Endpoint & model used for Planning Analysis and Autonomous AI Replanning")
        self._populate_replan_ai_combo(
            str(st_init.get("replan_endpoint") or "auto"),
            str(st_init.get("replan_model") or ""),
        )
        self.replan_ai_combo.currentIndexChanged.connect(self._on_replan_ai_changed)
        al.addWidget(self.replan_ai_combo, 1)

        self.analyze_plan_btn = W.QPushButton("🧠 Analyze Plan")
        self.analyze_plan_btn.setToolTip("Compare this plan against live CAPABILITIES.json & endpoints before running")
        self.analyze_plan_btn.setStyleSheet(
            "QPushButton { background: #1E3A5F; border: 1px solid #3B82F6; color: #DBEAFE; border-radius: 5px; padding: 3px 9px; font-size: 9px; font-weight: 700; }"
            "QPushButton:hover { background: #2563EB; color: #FFFFFF; }"
        )
        self.analyze_plan_btn.clicked.connect(self._open_plan_analysis_dialog)
        al.addWidget(self.analyze_plan_btn)

        self.show_history_btn = W.QPushButton("🗂 History: ON")
        self.show_history_btn.setCheckable(True)
        self.show_history_btn.setChecked(True)
        self.show_history_btn.setToolTip("Show/hide discarded, replaced, and split parent history boxes and lineage connectors")
        self._style_history_btn(True)
        self.show_history_btn.clicked.connect(self._on_toggle_history)
        al.addWidget(self.show_history_btn)

        al.addWidget(W.QLabel("Rev:"))
        self.rev_combo = W.QComboBox()
        self.rev_combo.setMinimumWidth(145)
        self.rev_combo.setToolTip("Immutable plan snapshots saved in .fleet/revisions/")
        al.addWidget(self.rev_combo)

        self.restore_rev_btn = W.QPushButton("↺ Restore")
        self.restore_rev_btn.setToolTip("Restore selected snapshot (auto-backs up current plan first)")
        self.restore_rev_btn.clicked.connect(self._on_restore_revision)
        al.addWidget(self.restore_rev_btn)
        root.addWidget(auto_bar)

        # Main Split: Native Scrollable Graphical DAG Canvas (left) + Report Drawer (right)
        body = W.QHBoxLayout()
        body.setSpacing(10)

        self.canvas = _PipelineCanvas()
        self.scroll = W.QScrollArea()
        self.scroll.setWidget(self.canvas)
        self.scroll.setWidgetResizable(False)
        self.scroll.setFrameShape(W.QFrame.NoFrame)
        self.scroll.setStyleSheet(
            "QScrollArea { background: #0B1118; border: 1px solid #223042; border-radius: 10px; }"
        )
        body.addWidget(self.scroll, 3)

        # Right Slide-out Inspector / Report Drawer
        drawer = W.QFrame()
        drawer.setObjectName("card")
        drawer.setFixedWidth(300)
        dlay = W.QVBoxLayout(drawer)
        dlay.setContentsMargins(12, 10, 12, 10)
        dlay.setSpacing(8)

        d_hdr = W.QLabel("VERIFICATION & BUG REPORT")
        d_hdr.setObjectName("section")
        dlay.addWidget(d_hdr)

        self.rep_title = W.QLabel("Click any block to inspect")
        self.rep_title.setStyleSheet("font-size: 11.5px; font-weight: 700; color: #F8FAFC;")
        self.rep_title.setWordWrap(True)
        self.rep_meta = W.QLabel("")
        self.rep_meta.setObjectName("subtitle")
        self.rep_meta.setWordWrap(True)
        dlay.addWidget(self.rep_title)
        dlay.addWidget(self.rep_meta)

        self.retry_dial = _RetrySpeedometerDial()
        dlay.addWidget(self.retry_dial)

        # Toggle between Bug/Abort Report, Live Thinking trace, and Worker/Analyzer Issues
        self._drawer_view = "report"
        self._last_thinking_text = ""
        vrow = W.QHBoxLayout()
        vrow.setSpacing(4)
        self.tab_report_btn = W.QPushButton("📋 Report")
        self.tab_report_btn.setCheckable(True)
        self.tab_report_btn.setChecked(True)
        self.tab_report_btn.clicked.connect(lambda: self._set_drawer_view("report"))
        self.tab_think_btn = W.QPushButton("🧠 Thinking")
        self.tab_think_btn.setCheckable(True)
        self.tab_think_btn.setToolTip("View live reasoning/thinking trace streamed from the active endpoint")
        self.tab_think_btn.clicked.connect(lambda: self._set_drawer_view("thinking"))
        self.tab_issues_btn = W.QPushButton("📌 Issues")
        self.tab_issues_btn.setCheckable(True)
        self.tab_issues_btn.setToolTip("View & resolve worker/analyzer issues without wasting retries or replanning")
        self.tab_issues_btn.clicked.connect(lambda: self._set_drawer_view("issues"))
        vrow.addWidget(self.tab_report_btn, 1)
        vrow.addWidget(self.tab_think_btn, 1)
        vrow.addWidget(self.tab_issues_btn, 1)
        dlay.addLayout(vrow)

        self.rep_text = W.QTextEdit()
        self.rep_text.setReadOnly(True)
        self.rep_text.document().setMaximumBlockCount(4000)
        self.rep_text.setStyleSheet(
            "QTextEdit { background: #0B1219; border: 1px solid #223042; border-radius: 6px; "
            "color: #E2E8F0; font-size: 9.5px; padding: 6px; }"
        )
        dlay.addWidget(self.rep_text, 1)

        # Inline Issue Resolution Panel (shown only when Issues tab is active)
        self.issue_panel = W.QFrame()
        self.issue_panel.setStyleSheet("QFrame { background: #101824; border: 1px solid #2A3A4F; border-radius: 6px; }")
        ipay = W.QVBoxLayout(self.issue_panel)
        ipay.setContentsMargins(7, 6, 7, 6)
        ipay.setSpacing(4)
        self.issue_res_input = W.QLineEdit()
        self.issue_res_input.setPlaceholderText("Answer, missing spec, or note to feed back to worker...")
        self.issue_res_input.setStyleSheet(
            "QLineEdit { background: #0B1219; border: 1px solid #334155; border-radius: 4px; color: #F8FAFC; padding: 4px 6px; font-size: 9.5px; }"
        )
        ipay.addWidget(self.issue_res_input)
        ibrow = W.QHBoxLayout()
        ibrow.setSpacing(4)
        self.issue_attach_btn = W.QPushButton("📎 Attach")
        self.issue_attach_btn.clicked.connect(self._attach_file_to_issue)
        self.issue_default_btn = W.QPushButton("Accept Default")
        self.issue_default_btn.clicked.connect(lambda: self._resolve_selected_issue(accept_default=True))
        self.issue_resolve_btn = W.QPushButton("✓ Resolve & Resume")
        self.issue_resolve_btn.setObjectName("primary")
        self.issue_resolve_btn.clicked.connect(lambda: self._resolve_selected_issue(accept_default=False))
        ibrow.addWidget(self.issue_attach_btn)
        ibrow.addWidget(self.issue_default_btn)
        ibrow.addWidget(self.issue_resolve_btn, 1)
        ipay.addLayout(ibrow)
        self._issue_attached_files: list[str] = []
        self.issue_panel.hide()
        dlay.addWidget(self.issue_panel)

        self.scrap_report_btn = W.QPushButton("📄 View Max-Retry Report")
        self.scrap_report_btn.setToolTip("View full accumulated max-retried-failed history & DO NOT REPEAT guardrails")
        self.scrap_report_btn.setStyleSheet(
            "QPushButton { background: #3B0764; border: 1px solid #7E22CE; color: #EDE9FE; border-radius: 5px; padding: 4px 8px; font-size: 9.5px; font-weight: 700; }"
            "QPushButton:hover { background: #581C87; border-color: #A855F7; }"
            "QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }"
        )
        self.scrap_report_btn.clicked.connect(self._open_scrap_report_dialog)
        self.scrap_report_btn.setEnabled(False)
        dlay.addWidget(self.scrap_report_btn)

        act_row = W.QHBoxLayout()
        act_row.setSpacing(6)
        self.abort_task_btn = W.QPushButton("⛔ Abort Task")
        self.abort_task_btn.setToolTip("Gracefully abort this task and request a partial-progress handoff report from the endpoint")
        self.abort_task_btn.setStyleSheet(
            "QPushButton { background: #7F1D1D; border: 1px solid #EF4444; color: #FEE2E2; border-radius: 5px; padding: 4px 8px; font-size: 9.5px; font-weight: 700; }"
            "QPushButton:hover { background: #991B1B; }"
            "QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }"
        )
        self.abort_task_btn.clicked.connect(self._abort_selected_task)
        self.abort_task_btn.setEnabled(False)

        self.redo_btn = W.QPushButton("⟲ Redo")
        self.redo_btn.setObjectName("primary")
        self.redo_btn.setToolTip("Retries run automatically — Redo unlocks only when max retry limit is reached or task is aborted")
        self.redo_btn.clicked.connect(self._redo_selected_task)
        self.redo_btn.setEnabled(False)

        self.replan_btn = W.QPushButton("🧩 Replan*")
        self.replan_btn.setToolTip("Last resort: split/recreate this task only when genuinely TOO_COMPLEX or after issues are resolved")
        self.replan_btn.setStyleSheet(
            "QPushButton { background: #1E3A5F; border: 1px solid #3B82F6; color: #DBEAFE; border-radius: 5px; padding: 4px 8px; font-size: 9.5px; font-weight: 700; }"
            "QPushButton:hover { background: #2563EB; color: #FFFFFF; }"
            "QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }"
        )
        self.replan_btn.clicked.connect(self._open_replan_dialog)
        self.replan_btn.setEnabled(False)

        self.edit_prompt_btn = W.QPushButton("✏ Edit Prompt")
        self.edit_prompt_btn.setToolTip("Edit this task's instruction, context_files, or verify_cmd inline")
        self.edit_prompt_btn.setStyleSheet(
            "QPushButton { background: #1E293B; border: 1px solid #475569; color: #E2E8F0; border-radius: 5px; padding: 4px 8px; font-size: 9.5px; font-weight: 700; }"
            "QPushButton:hover { background: #334155; border-color: #F59E0B; color: #FEF3C7; }"
            "QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }"
        )
        self.edit_prompt_btn.clicked.connect(self._open_edit_prompt_dialog)
        self.edit_prompt_btn.setEnabled(False)

        act_row.addWidget(self.abort_task_btn, 1)
        act_row.addWidget(self.edit_prompt_btn, 1)
        act_row.addWidget(self.replan_btn, 1)
        act_row.addWidget(self.redo_btn, 1)
        dlay.addLayout(act_row)

        body.addWidget(drawer)
        root.addLayout(body, 1)

        # Live refresh (1.5s) + thinking tail (500ms) + smooth arrow/dial animation (80ms)
        self._endpoints_refreshing = False
        self._endpoints_ready.connect(self._on_endpoints_refreshed)
        self._poll_timer = C.QTimer(self)
        self._poll_timer.setInterval(1500)
        self._poll_timer.timeout.connect(lambda: self.refresh(force=False))
        self._poll_timer.start()

        self._think_timer = C.QTimer(self)
        self._think_timer.setInterval(500)
        self._think_timer.timeout.connect(self._poll_thinking_trace)
        self._think_timer.start()

        self._anim_timer = C.QTimer(self)
        self._anim_timer.setInterval(80)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._anim_timer.start()

        self.refresh(force=True)

    _endpoints_ready = C.Signal(list)

    def _on_endpoints_refreshed(self, eps: list) -> None:
        self._endpoints_refreshing = False
        if eps:
            self._endpoints = eps
            self._last_sig = ""
            self.refresh(force=False)

    def _refresh_endpoints_async(self) -> None:
        if self._explicit_endpoints or self._endpoints_refreshing:
            return
        self._endpoints_refreshing = True

        def _work() -> None:
            try:
                eps = collect_available_endpoints(self.client)
            except Exception:
                eps = []
            self._endpoints_ready.emit(eps)

        threading.Thread(target=_work, daemon=True).start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, "_poll_timer") and not self._poll_timer.isActive():
            self._poll_timer.start()
        if hasattr(self, "_think_timer") and not self._think_timer.isActive():
            self._think_timer.start()
        if hasattr(self, "_anim_timer") and not self._anim_timer.isActive():
            self._anim_timer.start()
        self.refresh(force=False)

    def hideEvent(self, event) -> None:
        if hasattr(self, "_poll_timer"):
            self._poll_timer.stop()
        if hasattr(self, "_think_timer"):
            self._think_timer.stop()
        if hasattr(self, "_anim_timer"):
            self._anim_timer.stop()
        super().hideEvent(event)

    def _set_drawer_view(self, mode: str) -> None:
        self._drawer_view = mode if mode in ("report", "thinking", "issues") else "report"
        self.tab_report_btn.setChecked(self._drawer_view == "report")
        self.tab_think_btn.setChecked(self._drawer_view == "thinking")
        self.tab_issues_btn.setChecked(self._drawer_view == "issues")
        self.issue_panel.setVisible(self._drawer_view == "issues")
        self._last_thinking_text = ""
        if self._drawer_view == "thinking":
            self.rep_text.setStyleSheet(
                "QTextEdit { background: #080E14; border: 1px solid #1E3A5F; border-radius: 6px; "
                "color: #93C5FD; font-family: monospace; font-size: 9px; padding: 6px; }"
            )
            self._poll_thinking_trace(force=True)
        elif self._drawer_view == "issues":
            self.rep_text.setStyleSheet(
                "QTextEdit { background: #0E131B; border: 1px solid #78350F; border-radius: 6px; "
                "color: #FEF3C7; font-size: 9.5px; padding: 6px; }"
            )
            self._update_drawer()
        else:
            self.rep_text.setStyleSheet(
                "QTextEdit { background: #0B1219; border: 1px solid #223042; border-radius: 6px; "
                "color: #E2E8F0; font-size: 9.5px; padding: 6px; }"
            )
            self._update_drawer()

    def _attach_file_to_issue(self) -> None:
        if not self._current_plan_path:
            return
        ws = str(Path(self._current_plan_path).parent.parent)
        files, _ = W.QFileDialog.getOpenFileNames(self, "Attach Reference / Input File", ws)
        if files:
            self._issue_attached_files.extend(files)
            names = ", ".join(Path(f).name for f in self._issue_attached_files[-3:])
            self.issue_res_input.setPlaceholderText(f"Attached: {names} — add note or click Resolve")

    def _resolve_selected_issue(self, accept_default: bool = False) -> None:
        if not self._selected_tid or not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        istore = IssueStore(ws)
        open_list = istore.open_issues_for_task(self._selected_tid)
        if not open_list:
            return
        note = self.issue_res_input.text().strip()
        attached = list(self._issue_attached_files)
        for iss in open_list:
            istore.resolve_issue(
                str(iss["id"]),
                resolution=note,
                resolved_by="user",
                attached_files=attached,
                accept_default=accept_default,
            )
        self._issue_attached_files.clear()
        self.issue_res_input.clear()
        self.issue_res_input.setPlaceholderText("Answer, missing spec, or note to feed back to worker...")
        ps = PlanStore(ws)
        ps.update_task(
            self._selected_tid,
            status="pending",
            paused_branch=False,
            open_issue_count=0,
            error_type="",
            stage="Issue resolved — ready to resume",
            last_error="",
            diagnosis_alert="",
        )
        ps.refresh_phase_gates()
        self._last_sig = ""
        self.refresh(force=True)

    def _poll_thinking_trace(self, force: bool = False) -> None:
        if self._drawer_view != "thinking" or not self._selected_tid or not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        txt = read_thinking_log(ws, self._selected_tid)
        if not txt:
            txt = f"No thinking trace captured yet for {self._selected_tid}.\nLive reasoning streams here automatically while the endpoint is working."
        if not force and txt == self._last_thinking_text:
            return
        self._last_thinking_text = txt
        self.rep_text.setPlainText(txt)
        sb = self.rep_text.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _abort_selected_task(self) -> None:
        if not self._selected_tid or not self._current_plan_path:
            return
        tid = self._selected_tid
        ws = Path(self._current_plan_path).parent.parent
        self.abort_task_btn.setEnabled(False)
        self.abort_task_btn.setText("Aborting…")
        if self._runner is not None and self._runner.is_running():
            self._runner.abort_task(tid)
        else:
            # No live runner thread -> write graceful salvage abort report directly
            ps = PlanStore(ws)
            plan = ps.load_plan()
            task = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == tid), None)
            if task:
                ep = ((task.get("assigned_endpoints") or [""])[0] or str(task.get("last_worker") or ""))
                rb = int(
                    task.get("retry_budget")
                    if task.get("retry_budget") is not None
                    else default_retry_budget(str(task.get("complexity") or "medium"))
                )
                arep = write_abort_report(
                    ws,
                    tid,
                    endpoint=ep,
                    attempts=int(task.get("attempts") or 0),
                    retry_budget=rb,
                    handoff_summary=f"Task '{tid}' aborted by user. Existing target files & trace preserved.",
                    target_files=list(task.get("target_files") or []),
                    thinking_tail=read_thinking_log(ws, tid, tail_chars=4000),
                    last_error=str(task.get("last_error") or ""),
                    task_title=str(task.get("title") or ""),
                )
                ps.update_task(
                    tid,
                    status="aborted",
                    paused_branch=False,
                    terminated_reason="user_aborted",
                    abort_report_path=str(arep.get("json_path") or ""),
                    last_error="Aborted by user — graceful handoff report saved.",
                )
        self.refresh(force=True)

    def _on_anim_tick(self) -> None:
        self.canvas.advance_animation()
        self.retry_dial.tick()
        for c in self._card_widgets.values():
            c.tick_visual()

    def _discover_plans(self) -> list[str]:
        if self._explicit_plan:
            return [self._explicit_plan]
        st = self.store.read()
        out: list[str] = []
        active = str(st.get("active_plan_path") or "").strip()
        if active:
            out.append(active)
        for p in st.get("tracked_plans") or []:
            if p and str(p) not in out:
                out.append(str(p))
        return out

    def _on_session_changed(self, _idx: int) -> None:
        path = self.session_combo.currentData()
        if path:
            self._current_plan_path = str(path)
            self._selected_tid = ""
            self._last_sig = ""
            self.refresh(force=True)

    def _ensure_runner(self) -> PipelineRunner | None:
        if not self._current_plan_path:
            return None
        ws = str(Path(self._current_plan_path).parent.parent)
        if self._runner is None or self._runner_ws != ws:
            if self._runner is not None:
                try:
                    self._runner.stop()
                except Exception:
                    pass
            self._runner = PipelineRunner(ws, client=self.client)
            self._runner_ws = ws
        return self._runner

    def _start_or_resume(self) -> None:
        r = self._ensure_runner()
        if r is not None:
            r.resume()
            self.sub_lbl.setText(self.sub_lbl.text().split("  •  LIVE")[0] + "  •  LIVE RUNNING")

    def _pause_pipeline(self) -> None:
        if self._runner is not None:
            self._runner.pause()

    def _stop_pipeline(self) -> None:
        if self._runner is not None:
            self._runner.stop()

    def _on_assign_worker(self, tid: str, ep: str) -> None:
        if not self._current_plan_path:
            return
        PlanStore(Path(self._current_plan_path).parent.parent).set_task_assignment(tid, ep)
        C.QTimer.singleShot(0, lambda: self.refresh(force=True))

    def _on_retry_budget(self, tid: str, val: int) -> None:
        if not self._current_plan_path:
            return
        ps = PlanStore(Path(self._current_plan_path).parent.parent)
        plan = ps.load_plan()
        cur = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == tid), None)
        cur_ep = (cur.get("assigned_endpoints") or [""])[0] if cur else ""
        ps.set_task_assignment(tid, cur_ep, retry_budget=val)

    def _on_priority_changed(self, tid: str, val: int) -> None:
        if not self._current_plan_path:
            return
        ps = PlanStore(Path(self._current_plan_path).parent.parent)
        plan = ps.load_plan()
        cur = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == tid), None)
        cur_ep = (cur.get("assigned_endpoints") or [""])[0] if cur else ""
        ps.set_task_assignment(tid, cur_ep, priority=val)
        C.QTimer.singleShot(0, lambda: self.refresh(force=True))

    def _redo_selected_task(self) -> None:
        if not self._selected_tid or not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        ps = PlanStore(ws)
        plan = ps.load_plan()
        task = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == self._selected_tid), None)
        if not task:
            return
        if str(task.get("status") or "").lower() == "mcp_required":
            req_mcps = detect_required_mcps(task)
            en_dom = self.client.store.read().get("enabled_domains") or {}
            missing = [m for m in req_mcps if not en_dom.get(DOMAIN_FOR_MCP.get(m, m), False)]
            if missing:
                self._prompt_enable_mcp(self._selected_tid, missing)
                return
        scrap_updates: dict[str, Any] = {}
        # Snapshot failed attempt into max-retried-failed memory before resetting so redos never repeat it
        # (skip if pipeline_runner already wrote a scrap report for this terminated/paused run at the same attempt count)
        already_scrapped = False
        if task and (task.get("paused_branch") or task.get("terminated_reason") == "max_retries") and task.get("scrap_report_path"):
            existing_s = load_scrap_report(ws, self._selected_tid)
            last_r = (existing_s.get("runs") or [{}])[-1]
            if int(last_r.get("attempts") or -1) == int(task.get("attempts") or 0):
                already_scrapped = True
        if task and not already_scrapped and str(task.get("status") or "").lower() != "passed" and int(task.get("attempts") or 0) > 0:
            last_rep = load_verify_report(ws, self._selected_tid)
            att_reps = [last_rep] if last_rep else []
            rb = int(
                task.get("retry_budget")
                if task.get("retry_budget") is not None
                else default_retry_budget(str(task.get("complexity") or "medium"))
            )
            ep_now = ((task.get("assigned_endpoints") or [""])[0] or str(task.get("last_worker") or ""))
            srep = write_scrap_report(
                ws,
                self._selected_tid,
                reason=str(task.get("last_error") or "Manual redo requested after failed attempts"),
                endpoint=ep_now,
                attempts=int(task.get("attempts") or 0),
                retry_budget=rb,
                bug_history=list(task.get("bug_history") or []),
                attempt_reports=att_reps,
                task_title=str(task.get("title") or ""),
                role=str(task.get("role") or ""),
            )
            scrap_updates = {
                "scrap_report_path": str(srep.get("json_path") or ""),
                "scrap_count": int(srep.get("scrap_count") or 1),
            }
        ps.reset_task_for_redo(self._selected_tid)
        ps.update_task(
            self._selected_tid,
            attempts=0,
            paused_branch=False,
            stagnated=False,
            bug_history=[],
            **scrap_updates,
        )
        self._start_or_resume()
        self.refresh(force=True)

    def _prompt_enable_mcp(self, tid: str, missing_mcps: list[str]) -> None:
        """Prompt user to enable missing MCP domain(s) and retry the paused task."""
        if not missing_mcps or not self._current_plan_path:
            return
        names = ", ".join(m.upper() for m in missing_mcps)
        box = W.QMessageBox(self)
        box.setWindowTitle("Required MCP Server Disabled")
        box.setIcon(W.QMessageBox.Warning)
        box.setText(f"Task '{tid}' requires MCP server(s): {names}")
        box.setInformativeText("Enable the required MCP server(s) now and retry this task?")
        box.setStyleSheet(
            "QMessageBox { background: #0E141B; color: #F8FAFC; }"
            "QLabel { color: #E2E8F0; font-size: 11px; }"
            "QPushButton { background: #1E293B; border: 1px solid #334155; color: #F8FAFC; border-radius: 5px; padding: 4px 12px; font-weight: 700; }"
            "QPushButton:hover { background: #2A3A4F; border-color: #60A5FA; }"
        )
        en_btn = box.addButton("Enable & Retry", W.QMessageBox.AcceptRole)
        box.addButton("Keep Paused", W.QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is en_btn:
            for m in missing_mcps:
                self.client.store.set_domain(DOMAIN_FOR_MCP.get(m, m), True)
            ps = PlanStore(Path(self._current_plan_path).parent.parent)
            ps.update_task(tid, status="pending", paused_branch=False, missing_mcps=[], last_error="")
            self._prompted_mcp_tasks.discard(tid)
            self._start_or_resume()
            self.refresh(force=True)

    def _select_task(self, tid: str) -> None:
        if self._selected_tid == tid:
            self._update_drawer()
            return
        self._selected_tid = tid
        self._update_drawer()
        # Highlight selection border in-place without rebuilding anything
        plan = load_json_safe(Path(self._current_plan_path), {}) if self._current_plan_path else {}
        if plan:
            self._render_board(plan)

    def _update_drawer(self) -> None:
        if not self._selected_tid or not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        plan = load_json_safe(Path(self._current_plan_path), {})
        task = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == self._selected_tid), None)
        if not task:
            return
        self.rep_title.setText(f"{task.get('id')} — {task.get('title', '')}")
        ep = ", ".join(task.get("assigned_endpoints") or []) or "unassigned"
        rb = int(
            task.get("retry_budget")
            if task.get("retry_budget") is not None
            else default_retry_budget(str(task.get("complexity") or "medium"))
        )
        att = int(task.get("attempts") or 0)
        st = str(task.get("status") or "pending").upper()
        st_low = st.lower()
        paused = " · BRANCH PAUSED" if task.get("paused_branch") else ""
        self.rep_meta.setText(f"Endpoint: {ep}  •  Status: {st}{paused}  •  Tries: {att}/{rb}")
        self.retry_dial.set_retry_state(att, rb, st, paused=bool(task.get("paused_branch")))

        # Retries run automatically; only enable Redo Task once max retry limit is reached or task is aborted
        is_active_work = st_low in ("running", "verify_failed")
        self.abort_task_btn.setText("⛔ Abort Task")
        self.abort_task_btn.setEnabled(is_active_work)

        max_reached = (
            st_low != "passed"
            and st_low != "needs_input"
            and (
                st_low in ("failed", "aborted", "blocked_fatal")
                or (rb > 0 and att >= rb)
                or (bool(task.get("paused_branch")) and st_low not in ("mcp_required", "needs_input"))
            )
        )
        has_diag_alert = bool(str(task.get("diagnosis_alert") or "").strip()) and st_low != "passed"
        self.edit_prompt_btn.setEnabled(st_low != "passed")
        if st_low == "mcp_required":
            self.redo_btn.setText("🔌 Enable MCP")
            self.redo_btn.setEnabled(True)
            self.replan_btn.setEnabled(False)
        elif max_reached:
            self.redo_btn.setText("⟲ Redo")
            self.redo_btn.setEnabled(True)
            self.replan_btn.setEnabled(True)
        else:
            self.redo_btn.setText("⟲ Redo")
            self.redo_btn.setEnabled(False)
            self.replan_btn.setEnabled(has_diag_alert)

        if self._drawer_view == "thinking":
            self._poll_thinking_trace(force=True)
            return

        istore = IssueStore(ws)
        t_issues = istore.list_issues(task_id=self._selected_tid)
        open_iss = [i for i in t_issues if i.get("status") == "open"]
        self.tab_issues_btn.setText(f"📌 Issues ({len(open_iss)})" if open_iss else "📌 Issues")
        if self._drawer_view == "issues":
            self.issue_resolve_btn.setEnabled(bool(open_iss))
            self.issue_default_btn.setEnabled(any(bool(i.get("default_suggestion")) for i in open_iss))
            ilines: list[str] = []
            if open_iss:
                ilines.append(f"━━━ OPEN ISSUES ({len(open_iss)}) — RESOLVE TO RESUME WITHOUT REPLANNING ━━━")
                for i in open_iss:
                    ilines.append(f"[{i.get('id')}] {i.get('type')} ({i.get('source', 'worker')})")
                    ilines.append(f"  Title:  {i.get('title', '')}")
                    ilines.append(f"  Needed: {i.get('needed', '')}")
                    if i.get("default_suggestion"):
                        ilines.append(f"  Default: {i.get('default_suggestion')}")
                    if i.get("evidence"):
                        ilines.append(f"  Evidence: {str(i.get('evidence'))[:240]}")
                    ilines.append("")
            else:
                ilines.append("No open issues for this task.\nWorkers & analyzers post missing data/datasheet/spec requests here instead of wasting retries or replanning.")
            res_iss = [i for i in t_issues if i.get("status") == "resolved"]
            if res_iss:
                ilines.append("\n━━━ RESOLVED HISTORY ━━━")
                for i in res_iss[-10:]:
                    ilines.append(f"✓ [{i.get('id')}] {i.get('type')}: {i.get('title')} → {i.get('resolution')}")
            self.rep_text.setPlainText("\n".join(ilines))
            return

        rep = load_verify_report(ws, self._selected_tid)
        diag_rep = load_diagnosis_report(ws, self._selected_tid)
        abort_rep = load_abort_report(ws, self._selected_tid) if st_low == "aborted" else {}
        scrap_rep = load_scrap_report(ws, self._selected_tid)
        lines: list[str] = []
        # Plan lineage & field-level before/after diff section
        lineage_lines: list[str] = []
        ch_type_d = str(task.get("change_type") or "").lower()
        if task.get("needs_review") and st_low == "passed":
            lineage_lines.append(f"⚠ NEEDS REVIEW: {task.get('review_reason') or 'Upstream task changed — inspect if rerun is needed'}")
        if task.get("discard_reason"):
            lineage_lines.append(f"Archive reason: {task.get('discard_reason')}")
        if task.get("replaced_by"):
            lineage_lines.append(f"Replaced by: {', '.join(task.get('replaced_by') or [])}")
        if task.get("replaces"):
            lineage_lines.append(f"Replaces: {', '.join(task.get('replaces') or [])}")
        if task.get("split_into"):
            lineage_lines.append(f"Split into subtasks: {', '.join(task.get('split_into') or [])}")
        if task.get("parent_task_id"):
            lineage_lines.append(f"Parent task: {task.get('parent_task_id')}")
        if ch_type_d == "added":
            lineage_lines.append(f"+ Added in revision {task.get('added_in_rev', '?')}")
        if task.get("edit_reason"):
            lineage_lines.append(f"Edit reason: {task.get('edit_reason')}")
        diffs_d = list(task.get("change_diff") or [])
        if diffs_d:
            lineage_lines.append(f"Modified fields ({len(diffs_d)}):")
            for df in diffs_d[-12:]:
                fld = df.get("field", "?")
                rv = f" [rev {df.get('rev')}]" if df.get("rev") else ""
                kind = str(df.get("kind") or "modified")
                if df.get("added") or df.get("removed"):
                    lineage_lines.append(f"  ~ {fld}{rv}:")
                    for a_it in (df.get("added") or [])[:6]:
                        lineage_lines.append(f"    + {a_it}")
                    for r_it in (df.get("removed") or [])[:6]:
                        lineage_lines.append(f"    - {r_it}")
                elif kind == "added":
                    lineage_lines.append(f"  + {fld}{rv}: {df.get('after')}")
                elif kind == "removed":
                    lineage_lines.append(f"  - {fld}{rv}: {df.get('before')}")
                else:
                    lineage_lines.append(f"  ~ {fld}{rv}:")
                    lineage_lines.append(f"    - {df.get('before')}")
                    lineage_lines.append(f"    + {df.get('after')}")
        if lineage_lines:
            lines.append("━━━ PLAN LINEAGE & CHANGE DIFF ━━━")
            lines.extend(lineage_lines)
            lines.append("")
        if diag_rep and st_low != "passed":
            lines.append(f"━━━ AI ROOT-CAUSE DIAGNOSIS ({diag_rep.get('category', 'DIAGNOSIS')}) ━━━")
            lines.append(
                f"Trigger: {diag_rep.get('trigger_kind', '')} ({diag_rep.get('streak_count', 0)}×) · "
                f"Action: {diag_rep.get('recommended_action', '')} · "
                f"By: {diag_rep.get('analyzed_by', '')}"
            )
            for b in (diag_rep.get("summary_bullets") or []):
                lines.append(f"  • {b}")
            if diag_rep.get("suggested_fix"):
                lines.append(f"Suggested Fix: {diag_rep.get('suggested_fix')}")
            lines.append("")
        elif task.get("context_warning") and st_low != "passed":
            lines.append(f"⚠ PRE-FLIGHT CONTEXT WARNING: {task.get('context_warning')}")
            lines.append("")
        if abort_rep:
            lines.append("━━━ GRACEFUL ABORT HANDOFF REPORT ━━━")
            lines.append(f"Endpoint: {abort_rep.get('endpoint', '')} ({abort_rep.get('model') or 'default'}) · Try {abort_rep.get('attempts', 0)}/{abort_rep.get('retry_budget', 0)}")
            lines.append("")
            lines.append(str(abort_rep.get("handoff_summary") or ""))
            fp_list = abort_rep.get("files_present") or []
            if fp_list:
                lines.append("")
                lines.append("Files preserved on disk:")
                for fp in fp_list:
                    lines.append(f"  • {fp.get('path')} ({fp.get('bytes', 0)} bytes)")
            lines.append("")
        if rep:
            lines.append(rep.get("summary", ""))
            lines.append("")
            for b in rep.get("bugs") or []:
                lines.append(f"[{b.get('severity', 'med').upper()}] {b.get('id')} ({b.get('location', '')})")
                lines.append(f"  Actual: {b.get('actual', '')}")
                lines.append(f"  Fix:    {b.get('fix_instruction', '')}")
                lines.append("")
        else:
            err = str(task.get("last_error") or "").strip()
            if err:
                lines.append(f"Last message:\n{err}")
            else:
                lines.append("No verification report yet.\nRuns automatically when this task completes.")

        if scrap_rep:
            sc_n = int(scrap_rep.get("scrap_count") or 1)
            self.scrap_report_btn.setText(f"📄 View Max-Retry Report ({sc_n}×)")
            self.scrap_report_btn.setEnabled(True)
            lines.append("")
            lines.append(f"━━━ MAX-RETRIED-FAILED MEMORY ({sc_n}× scrapped) ━━━")
            lines.append(f"Reason: {scrap_rep.get('latest_reason', '')}")
            if scrap_rep.get("endpoints_tried"):
                lines.append(f"Tried:  {', '.join(scrap_rep.get('endpoints_tried') or [])}")
            lines.append("Mistakes auto-injected as DO NOT REPEAT on redo:")
            for m in (scrap_rep.get("repeated_mistakes") or [])[:8]:
                loc = f" [{m.get('location')}]" if m.get("location") else ""
                lines.append(f"• [{str(m.get('severity', 'med')).upper()} ×{m.get('count', 1)}]{loc} {m.get('actual', '')}")
                lines.append(f"  Avoid: {m.get('avoidance_rule', '')}")
        else:
            self.scrap_report_btn.setText("📄 No Max-Retry Report Yet")
            self.scrap_report_btn.setEnabled(False)
        self.rep_text.setPlainText("\n".join(lines).strip())

    def _open_scrap_report_dialog(self, task_id: str | bool = "") -> None:
        tid = task_id if isinstance(task_id, str) and task_id else self._selected_tid
        if not tid or not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        rep = load_scrap_report(ws, tid)
        if not rep:
            return
        dlg = ScrapReportDialog(ws, tid, rep, parent=self)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._scrap_dlg = dlg

    def _open_replan_dialog(self, task_id: str | bool = "") -> None:
        tid = task_id if isinstance(task_id, str) and task_id else self._selected_tid
        if not tid or not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        diag = load_diagnosis_report(ws, tid)
        prefill = ""
        if diag:
            prefill = (
                f"[{diag.get('category', 'DIAGNOSIS')}] {diag.get('suggested_fix', '')} "
                + " ".join(diag.get("summary_bullets") or [])
            ).strip()[:360]
        dlg = ReplanTaskDialog(
            ws,
            tid,
            endpoints=self._endpoints,
            client=self.client,
            initial_guidance=prefill,
            on_applied=lambda: self.refresh(force=True),
            on_redo_as_is=lambda: (self._select_task(tid), self._redo_selected_task()),
            parent=self,
        )
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._replan_dlg = dlg

    def _style_auto_replan_btn(self, enabled: bool) -> None:
        if enabled:
            self.auto_replan_btn.setText("🤖 Auto-Replan: ON")
            self.auto_replan_btn.setStyleSheet(
                "QPushButton { background: #14532D; border: 1px solid #22C55E; color: #DCFCE7; border-radius: 5px; padding: 3px 8px; font-size: 9px; font-weight: 700; }"
                "QPushButton:hover { background: #166534; }"
            )
        else:
            self.auto_replan_btn.setText("🤖 Auto-Replan: OFF")
            self.auto_replan_btn.setStyleSheet(
                "QPushButton { background: #1E293B; border: 1px solid #475569; color: #94A3B8; border-radius: 5px; padding: 3px 8px; font-size: 9px; font-weight: 700; }"
                "QPushButton:hover { border-color: #60A5FA; color: #E2E8F0; }"
            )

    def _on_auto_replan_toggled(self, checked: bool) -> None:
        self._style_auto_replan_btn(bool(checked))
        self.store.update(auto_replan_enabled=bool(checked))

    def _style_history_btn(self, shown: bool) -> None:
        if shown:
            self.show_history_btn.setText("🗂 History: ON")
            self.show_history_btn.setStyleSheet(
                "QPushButton { background: #1E293B; border: 1px solid #6366F1; color: #C7D2FE; border-radius: 5px; padding: 3px 8px; font-size: 9px; font-weight: 700; }"
                "QPushButton:hover { background: #312E81; color: #FFFFFF; }"
            )
        else:
            self.show_history_btn.setText("🗂 History: OFF")
            self.show_history_btn.setStyleSheet(
                "QPushButton { background: #0F172A; border: 1px solid #334155; color: #64748B; border-radius: 5px; padding: 3px 8px; font-size: 9px; font-weight: 700; }"
                "QPushButton:hover { background: #1E293B; color: #CBD5E1; }"
            )

    def _on_toggle_history(self, checked: bool) -> None:
        self._show_history = bool(checked)
        self._style_history_btn(self._show_history)
        self._last_sig = ""
        self.refresh(force=True)

    def _refresh_rev_combo(self, plan: dict[str, Any]) -> None:
        if not self._current_plan_path or self.rev_combo.view().isVisible():
            return
        ws = Path(self._current_plan_path).parent.parent
        revs = PlanStore(ws).list_revisions()
        cur_items = [self.rev_combo.itemData(i) for i in range(self.rev_combo.count())]
        want_items = [r["rev"] for r in revs]
        if want_items != cur_items:
            self.rev_combo.blockSignals(True)
            self.rev_combo.clear()
            if not revs:
                self.rev_combo.addItem("No snapshots yet", 0)
            else:
                for r in reversed(revs):
                    lbl = f"rev {r['rev']} · {r['reason']}"
                    if r.get("summary"):
                        lbl += f" — {r['summary'][:20]}"
                    self.rev_combo.addItem(lbl, r["rev"])
            self.rev_combo.blockSignals(False)
        self.restore_rev_btn.setEnabled(bool(revs))

    def _on_restore_revision(self) -> None:
        if not self._current_plan_path:
            return
        rev = int(self.rev_combo.currentData() or 0)
        if rev < 1:
            return
        ans = W.QMessageBox.question(
            self,
            "Restore Plan Snapshot",
            f"Restore plan to snapshot rev {rev}?\n\nYour current plan will be backed up automatically first (so this restore is undoable).",
        )
        if ans != W.QMessageBox.Yes:
            return
        ws = Path(self._current_plan_path).parent.parent
        PlanStore(ws).restore_revision(rev)
        self._last_sig = ""
        self.refresh(force=True)

    def _populate_replan_ai_combo(self, cur_ep: str, cur_model: str) -> None:
        choices: list[tuple[str, tuple[str, str]]] = [
            ("Auto (best healthy online)", ("auto", "")),
            ("OpenAI · gpt-6.3-astra", ("openai", "gpt-6.3-astra")),
            ("OpenAI · gpt-6.2-sol", ("openai", "gpt-6.2-sol")),
            ("OpenAI · gpt-6.1-sol", ("openai", "gpt-6.1-sol")),
            ("OpenAI · gpt-6.2-sol-fast", ("openai", "gpt-6.2-sol-fast")),
            ("Antigravity · default (agy)", ("agy-cli", "")),
            ("Antigravity · gemini-4-neon-high", ("agy-cli", "gemini-4-neon-high")),
            ("Antigravity · gemini-4-carbon-high", ("agy-cli", "gemini-4-carbon-high")),
            ("DeepSeek DGX (default)", ("deepseek", "")),
            ("NVIDIA · nemotron-3.5-lightning", ("nemotron", "nvidia/nemotron-3.5-lightning-30b-a3b")),
            ("NVIDIA · nemotron-3.5-super-vl", ("nemotron", "nvidia/nemotron-3.5-super-vl-120b-a12b")),
        ]
        for ep in self._endpoints:
            eid = str(ep.get("id") or "")
            if eid and eid not in ("openai", "agy-cli", "antigravity", "deepseek", "nemotron"):
                choices.append((str(ep.get("label") or eid), (eid, "")))
        self.replan_ai_combo.blockSignals(True)
        self.replan_ai_combo.clear()
        sel_idx = 0
        want = (cur_ep or "auto", cur_model or "")
        for idx, (lbl, pair) in enumerate(choices):
            self.replan_ai_combo.addItem(lbl, pair)
            if pair == want or (want[1] == "" and pair[0] == want[0] and sel_idx == 0):
                sel_idx = idx
        self.replan_ai_combo.setCurrentIndex(sel_idx)
        self.replan_ai_combo.blockSignals(False)

    def _on_replan_ai_changed(self, _idx: int) -> None:
        data = self.replan_ai_combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            self.store.update(replan_endpoint=str(data[0] or "auto"), replan_model=str(data[1] or ""))

    def _open_plan_analysis_dialog(self) -> None:
        if not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        dlg = PlanAnalysisDialog(
            ws,
            client=self.client,
            on_applied=lambda: self.refresh(force=True),
            parent=self,
        )
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._analysis_dlg = dlg

    def _open_edit_prompt_dialog(self) -> None:
        tid = self._selected_tid
        if not tid or not self._current_plan_path:
            return
        ws = Path(self._current_plan_path).parent.parent
        dlg = EditTaskPromptDialog(
            ws,
            tid,
            on_saved=lambda: self.refresh(force=True),
            parent=self,
        )
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._edit_prompt_dlg = dlg

    def refresh(self, force: bool = False) -> None:
        if force and not self._explicit_endpoints:
            self._refresh_endpoints_async()

        plans = self._discover_plans()
        cur_data = [self.session_combo.itemData(i) for i in range(self.session_combo.count())]
        if plans != cur_data:
            self.session_combo.blockSignals(True)
            self.session_combo.clear()
            for p in plans:
                self.session_combo.addItem(f"{Path(p).parent.parent.name} — {Path(p).name}", p)
            if self._current_plan_path in plans:
                self.session_combo.setCurrentIndex(plans.index(self._current_plan_path))
            elif plans:
                self._current_plan_path = plans[0]
                self.session_combo.setCurrentIndex(0)
            self.session_combo.blockSignals(False)

        if not self._current_plan_path or not Path(self._current_plan_path).is_file():
            self.title_lbl.setText("Pipeline Board — No Active Plan")
            self.sub_lbl.setText("Run fleet-plan in OpenCode to generate .fleet/plan.json.")
            return

        plan = load_json_safe(Path(self._current_plan_path), {})
        if not plan:
            return

        if not self._selected_tid and plan.get("tasks"):
            self._selected_tid = str(plan["tasks"][0].get("id") or "")

        st_cache = self.client.store.read()
        enabled_domains = st_cache.get("enabled_domains") or {}
        auto_replan_on = bool(st_cache.get("auto_replan_enabled", True))
        dom_sig = ",".join(f"{k}:{int(bool(v))}" for k, v in sorted(enabled_domains.items()))
        try:
            plan_mtime_ns = Path(self._current_plan_path).stat().st_mtime_ns
        except OSError:
            plan_mtime_ns = 0
        sig = f"{self._current_plan_path}:{plan_mtime_ns}:{plan.get('updated_at', 0)}:{plan.get('revision', 0)}:{plan.get('status', '')}:{len(plan.get('tasks', []))}:{self._selected_tid}:{dom_sig}:{int(auto_replan_on)}:{int(self._show_history)}"
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig
        self._render_board(plan, enabled_domains=enabled_domains, auto_replan_on=auto_replan_on)
        self._update_drawer()

    def _render_board(
        self,
        plan: dict[str, Any],
        enabled_domains: dict[str, bool] | None = None,
        auto_replan_on: bool | None = None,
    ) -> None:
        tasks = list(plan.get("tasks") or [])
        checks = list(plan.get("checklist") or [])
        phases = list(plan.get("phases") or [])
        gates = compute_phase_gate_status(plan)
        if enabled_domains is None or auto_replan_on is None:
            st_cache = self.client.store.read()
            if enabled_domains is None:
                enabled_domains = st_cache.get("enabled_domains") or {}
            if auto_replan_on is None:
                auto_replan_on = bool(st_cache.get("auto_replan_enabled", True))

        counts = compute_plan_counts(plan)
        passed_t = counts["active_passed"]
        active_tot = counts["active_total"]
        arch_cnt = counts["archived_count"]
        verified_c = counts["checks_passed"]
        checks_tot = counts["checks_total"]
        total_u = max(1, active_tot + checks_tot)
        pct = int(round(100.0 * (passed_t + verified_c) / total_u))
        cx_tier = str(plan.get("complexity_tier") or "").upper()
        cx_score = plan.get("complexity_score")
        cx_txt = f"  •  {cx_tier} ({cx_score}/10)" if cx_tier and cx_score is not None else ""
        arch_txt = f" • {arch_cnt} archived" if arch_cnt > 0 else ""
        rev_num = int(plan.get("revision") or 0)
        rev_txt = f"  •  rev {rev_num}" if rev_num > 0 else ""
        p_status = str(plan.get("status") or "").lower()
        if p_status == "erc_failed":
            run_txt = "  •  ⚠ ERC GATE FAILED"
        else:
            run_txt = "  •  LIVE RUNNING" if (self._runner and self._runner.is_running() and not self._runner.is_paused()) else ""

        self.title_lbl.setText(str(plan.get("title") or "Fleet Pipeline Board"))
        self.sub_lbl.setText(
            f"{len(phases) or 1} phase(s)  •  {passed_t}/{active_tot} active{arch_txt}  •  {verified_c}/{checks_tot} gates verified{rev_txt}{cx_txt}{run_txt}"
        )
        self.overall_bar.setValue(pct)
        self.overall_bar.setFormat(f"Pipeline: {pct}%  ({passed_t}/{active_tot} active{arch_txt} · {verified_c}/{checks_tot} checks)")
        self._refresh_rev_combo(plan)

        # Filter history boxes when Show History is toggled OFF
        vis_tasks = [t for t in tasks if (self._show_history or not is_archived_task(t))]

        # Group tasks into phase columns (fallback to waves if legacy plan has no phases)
        columns: list[tuple[str, str, str, list[dict[str, Any]]]] = []
        if phases:
            for p in phases:
                pid = str(p.get("id") or "")
                ptitle = str(p.get("title") or pid)
                gst = gates.get(pid, str(p.get("gate_status") or "pending")).upper()
                ptasks = [t for t in vis_tasks if str(t.get("phase_id") or "") == pid]
                if ptasks:
                    columns.append((f"PHASE {pid.lstrip('p').upper()} — {ptitle}", gst, pid, ptasks))
        if not columns:
            for wn, wtasks in compute_task_waves(vis_tasks)["grouped"]:
                columns.append((f"WAVE {wn}", "PENDING", f"w{wn}", wtasks))

        checks_by_task: dict[str, list[dict[str, Any]]] = {}
        for c in checks:
            tid = str(c.get("task_id") or "").strip()
            if tid:
                checks_by_task.setdefault(tid, []).append(c)

        card_pos: dict[str, tuple[float, float]] = {}
        card_size: dict[str, tuple[float, float]] = {}
        edges: list[tuple[G.QPainterPath, str, bool, bool, C.QPointF | None, C.QPointF | None]] = []
        ep_choices = [("", "— Unassigned —")] + [(e["id"], e["label"]) for e in self._endpoints]
        task_status_map = {str(t.get("id") or ""): str(t.get("status") or "pending").lower() for t in tasks}
        passed_id_set = {tid for tid, st in task_status_map.items() if st == "passed"}
        mcp_to_prompt: tuple[str, list[str]] | None = None
        replan_to_prompt: str | None = None

        # Compute per-endpoint series queues across all active (non-passed, non-archived) tasks sharing an endpoint
        ep_groups: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for idx_t, t in enumerate(tasks):
            if is_archived_task(t) or str(t.get("status") or "pending").lower() == "passed":
                continue
            eps_t = [str(e).strip() for e in (t.get("assigned_endpoints") or []) if str(e).strip()]
            if not eps_t:
                continue
            ek = _canonical_ep_key(eps_t[0])
            ep_groups.setdefault(ek, []).append((idx_t, t))
        series_map: dict[str, tuple[int, int, bool]] = {}
        series_chains: list[list[str]] = []
        for _ek, grp in ep_groups.items():
            if len(grp) < 2:
                continue
            grp.sort(key=lambda pair: (int(pair[1].get("priority") or 999), pair[0]))
            any_running = any(str(t.get("status") or "").lower() == "running" for _i, t in grp)
            chain: list[str] = []
            for pos, (_i, t) in enumerate(grp, 1):
                tid_s = str(t.get("id") or "")
                series_map[tid_s] = (pos, len(grp), any_running)
                chain.append(tid_s)
            series_chains.append(chain)

        active_cids: set[str] = set()
        active_tids: set[str] = set()
        max_col_h = 0.0

        for col_idx, (col_title, gate_st, cid, col_tasks) in enumerate(columns):
            x = COL_PAD_X + col_idx * (CARD_W + COL_GAP)
            active_cids.add(cid)

            # Reuse or create phase header frame
            if cid not in self._hdr_widgets:
                hdr_w = W.QFrame(self.canvas)
                hdr_w.setFixedSize(CARD_W, 30)
                hdr_w.setStyleSheet("QFrame { background: #131C27; border: 1px solid #223042; border-radius: 6px; }")
                hl = W.QHBoxLayout(hdr_w)
                hl.setContentsMargins(8, 2, 6, 2)
                hl.setSpacing(4)
                ht = W.QLabel("")
                ht.setStyleSheet("font-size: 9px; font-weight: 700; color: #E2E8F0; border: 0; background: transparent;")
                gb = W.QLabel("")
                hl.addWidget(ht, 1)
                hl.addWidget(gb)
                self._hdr_widgets[cid] = (hdr_w, ht, gb)
            hdr_w, ht, gb = self._hdr_widgets[cid]
            gcol = {"VERIFIED": ("#14532D", "#86EFAC"), "FAILED": ("#7F1D1D", "#FCA5A5")}.get(
                gate_st, ("#78350F", "#FDE68A")
            )
            ht.setText(col_title[:24])
            ht.setToolTip(col_title)
            gb.setText(gate_st)
            gb.setStyleSheet(
                f"background: {gcol[0]}; color: {gcol[1]}; border-radius: 4px; padding: 1px 5px; font-size: 8px; font-weight: 700; border: 0;"
            )
            hdr_w.move(int(x), 12)
            hdr_w.show()

            cur_y = float(12 + HEADER_H)
            for _r_idx, t in enumerate(col_tasks):
                tid = str(t.get("id") or "")
                active_tids.add(tid)
                is_sub = bool(t.get("is_subtask"))
                cw = CARD_W_SUB if is_sub else CARD_W
                ch = CARD_H_SUB if is_sub else CARD_H
                tx = x + (SUB_INDENT_X if is_sub else 0)
                y = cur_y
                cur_y += ch + (12 if is_sub else ROW_GAP)
                card_pos[tid] = (tx, y)
                card_size[tid] = (cw, ch)

                st_raw = str(t.get("status") or "pending").lower()
                attempts = int(t.get("attempts") or 0)
                req_mcps = detect_required_mcps(t)
                if st_raw == "mcp_required" and tid not in self._prompted_mcp_tasks and mcp_to_prompt is None:
                    miss = list(
                        t.get("missing_mcps")
                        or [m for m in req_mcps if not enabled_domains.get(DOMAIN_FOR_MCP.get(m, m), False)]
                    )
                    if miss:
                        mcp_to_prompt = (tid, miss)
                rb_t = int(
                    t.get("retry_budget")
                    if t.get("retry_budget") is not None
                    else default_retry_budget(str(t.get("complexity") or "medium"))
                )
                if (
                    not auto_replan_on
                    and st_raw == "failed"
                    and (str(t.get("terminated_reason") or "") == "max_retries" or (rb_t > 0 and attempts >= rb_t))
                    and tid not in self._prompted_replan_tasks
                    and replan_to_prompt is None
                ):
                    replan_to_prompt = tid

                card = self._card_widgets.get(tid)
                if card is None:
                    card = _TaskCard(
                        tid,
                        on_select=self._select_task,
                        on_assign=self._on_assign_worker,
                        on_retry=self._on_retry_budget,
                        on_priority=self._on_priority_changed,
                        on_open_scrap=self._open_scrap_report_dialog,
                        parent=self.canvas,
                    )
                    self._card_widgets[tid] = card
                deps_t = [str(d).strip() for d in (t.get("depends_on") or []) if str(d).strip()]
                is_next_sched = (
                    st_raw == "pending"
                    and bool(t.get("assigned_endpoints"))
                    and all(d in passed_id_set for d in deps_t)
                )
                card.update_state(
                    task=t,
                    ep_choices=ep_choices,
                    enabled_domains=enabled_domains,
                    linked_checks=checks_by_task.get(tid) or [],
                    selected=(tid == self._selected_tid),
                    series_info=series_map.get(tid),
                    is_next_scheduled=is_next_sched,
                )
                card.move(int(tx), int(y))
                card.show()

                # Amber retry loop arc above cards that are actively retrying/fixing
                if st_raw in ("verify_failed",) or (attempts > 1 and st_raw == "running"):
                    lp = G.QPainterPath()
                    lp.moveTo(tx + cw * 0.72, y)
                    lp.cubicTo(tx + cw * 0.72, y - 16, tx + cw * 0.28, y - 16, tx + cw * 0.28, y)
                    edges.append((lp, "#F59E0B", True, False, None, None))
            max_col_h = max(max_col_h, cur_y)

        # Safely schedule removal of stale widgets (only when switching plans / tasks removed)
        for old_cid in list(self._hdr_widgets.keys()):
            if old_cid not in active_cids:
                hw, _ht, _gb = self._hdr_widgets.pop(old_cid)
                hw.hide()
                hw.deleteLater()
        for old_tid in list(self._card_widgets.keys()):
            if old_tid not in active_tids:
                cw = self._card_widgets.pop(old_tid)
                cw.hide()
                cw.deleteLater()

        # Build curved dependency arrows between connected cards
        dep_pairs: set[tuple[str, str]] = set()
        for t in vis_tasks:
            tid = str(t.get("id") or "")
            if tid not in card_pos:
                continue
            dx, dy = card_pos[tid]
            dw, dh = card_size.get(tid, (CARD_W, CARD_H))
            end_pt = C.QPointF(dx - 2, dy + dh * 0.5)
            dst_st = task_status_map.get(tid, "pending")
            for dep in (t.get("depends_on") or []):
                dep_id = str(dep).strip()
                if dep_id not in card_pos:
                    continue
                dep_pairs.add((dep_id, tid))
                sx, sy = card_pos[dep_id]
                sw, sh = card_size.get(dep_id, (CARD_W, CARD_H))
                start_pt = C.QPointF(sx + sw, sy + sh * 0.5)
                mid_dx = max(28.0, (end_pt.x() - start_pt.x()) * 0.5)
                ctrl2 = C.QPointF(end_pt.x() - mid_dx, end_pt.y())
                path = G.QPainterPath(start_pt)
                path.cubicTo(C.QPointF(start_pt.x() + mid_dx, start_pt.y()), ctrl2, end_pt)
                src_st = task_status_map.get(dep_id, "pending")
                if dst_st == "running":
                    col, anim, dash = "#38BDF8", True, False
                elif src_st == "passed" and dst_st == "passed":
                    col, anim, dash = "#22C55E", False, False
                elif src_st == "passed":
                    col, anim, dash = "#38BDF8", True, False
                else:
                    col, anim, dash = "#475569", False, True
                edges.append((path, col, anim, dash, end_pt, ctrl2))

        # Lineage arrows: superseded -> replacement (amber dashed) and split parent -> subtask (indigo dashed)
        for t in vis_tasks:
            src_id = str(t.get("id") or "")
            if src_id not in card_pos:
                continue
            sx, sy = card_pos[src_id]
            sw, sh = card_size.get(src_id, (CARD_W, CARD_H))
            for rep_id in (t.get("replaced_by") or []):
                rid = str(rep_id).strip()
                if rid in card_pos:
                    dx, dy = card_pos[rid]
                    dw, dh = card_size.get(rid, (CARD_W, CARD_H))
                    sp = C.QPointF(sx + 10, sy + sh)
                    ep = C.QPointF(dx + 10, dy - 2)
                    c1 = C.QPointF(sp.x() - 18, (sp.y() + ep.y()) * 0.5)
                    c2 = C.QPointF(ep.x() - 18, (sp.y() + ep.y()) * 0.5)
                    lp = G.QPainterPath(sp)
                    lp.cubicTo(c1, c2, ep)
                    edges.append((lp, "#F59E0B", False, True, ep, c2))
            for sub_id in (t.get("split_into") or []):
                sid = str(sub_id).strip()
                if sid in card_pos:
                    dx, dy = card_pos[sid]
                    _dw, dh = card_size.get(sid, (CARD_W_SUB, CARD_H_SUB))
                    sp = C.QPointF(sx + 12, sy + sh)
                    ep = C.QPointF(dx - 2, dy + dh * 0.5)
                    c1 = C.QPointF(sp.x(), ep.y())
                    c2 = C.QPointF(sp.x() + 6, ep.y())
                    lp = G.QPainterPath(sp)
                    lp.cubicTo(c1, c2, ep)
                    edges.append((lp, "#818CF8", False, True, ep, c2))

        # Draw violet dashed series-queue arrows (P1 -> P2 -> P3) for tasks sharing an endpoint
        for chain in series_chains:
            for a_id, b_id in zip(chain, chain[1:]):
                if (a_id, b_id) in dep_pairs or a_id not in card_pos or b_id not in card_pos:
                    continue
                ax, ay = card_pos[a_id]
                bx, by = card_pos[b_id]
                if abs(ax - bx) < 10.0:
                    # Stacked in same column -> draw clean right-side loop arrow from card A to card B
                    start_pt = C.QPointF(ax + CARD_W, ay + CARD_H * 0.72)
                    end_pt = C.QPointF(bx + CARD_W + 2, by + CARD_H * 0.28)
                    c1 = C.QPointF(ax + CARD_W + 26, start_pt.y())
                    c2 = C.QPointF(bx + CARD_W + 26, end_pt.y())
                else:
                    start_pt = C.QPointF(ax + CARD_W, ay + CARD_H * 0.72)
                    end_pt = C.QPointF(bx - 2, by + CARD_H * 0.28)
                    mid_dx = max(28.0, abs(end_pt.x() - start_pt.x()) * 0.45)
                    c1 = C.QPointF(start_pt.x() + mid_dx, start_pt.y())
                    c2 = C.QPointF(end_pt.x() - mid_dx, end_pt.y())
                spath = G.QPainterPath(start_pt)
                spath.cubicTo(c1, c2, end_pt)
                anim_s = task_status_map.get(a_id) == "running"
                edges.append((spath, "#A78BFA", anim_s, not anim_s, end_pt, c2))

        total_w = COL_PAD_X * 2 + max(1, len(columns)) * CARD_W + max(0, len(columns) - 1) * COL_GAP
        total_h = max(24 + HEADER_H + CARD_H + ROW_GAP, int(max_col_h) + 28)
        self.canvas.setFixedSize(int(total_w), int(total_h))
        if self._selected_tid and self._selected_tid in card_pos:
            sx, sy = card_pos[self._selected_tid]
            sw, sh = card_size.get(self._selected_tid, (CARD_W, CARD_H))
            self.canvas.set_selected_rect(C.QRectF(sx, sy, sw, sh))
        else:
            self.canvas.set_selected_rect(None)
        self.canvas.set_edges(edges)

        if mcp_to_prompt is not None and self.isVisible():
            mtid, mlist = mcp_to_prompt
            self._prompted_mcp_tasks.add(mtid)
            C.QTimer.singleShot(50, lambda _tid=mtid, _ml=mlist: self._prompt_enable_mcp(_tid, _ml))
        elif replan_to_prompt is not None and self.isVisible():
            rtid = replan_to_prompt
            self._prompted_replan_tasks.add(rtid)
            C.QTimer.singleShot(80, lambda _tid=rtid: self._open_replan_dialog(_tid))


class ScrapReportDialog(FramelessMixin, W.QWidget):
    """Tabbed viewer for `.fleet/reports/<task_id>.max-retried-failed.{json,md}`."""

    def __init__(self, workspace: Path, task_id: str, report: dict[str, Any], parent=None):
        super().__init__(parent)
        self.workspace = workspace
        self.task_id = task_id
        self.report = report
        self.setWindowTitle(f"Max-Retried-Failed Report — {task_id}")
        self.setAttribute(C.Qt.WA_DeleteOnClose, True)
        self.init_frameless(on_top=True)
        self.resize(760, 540)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        root = W.QVBoxLayout(shell)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        hdr = W.QHBoxLayout()
        tbox = W.QVBoxLayout()
        tbox.setSpacing(2)
        title = W.QLabel(f"Max-Retried-Failed Report — {task_id}  ({report.get('scrap_count', 1)}× scrapped)")
        title.setObjectName("title")
        eps = ", ".join(report.get("endpoints_tried") or []) or "—"
        sub = W.QLabel(f"{report.get('task_title') or task_id}  •  Workers tried: {eps}")
        sub.setObjectName("subtitle")
        tbox.addWidget(title)
        tbox.addWidget(sub)
        hdr.addLayout(tbox, 1)

        copy_btn = W.QPushButton("Copy Markdown")
        copy_btn.clicked.connect(self._copy_md)
        hdr.addWidget(copy_btn)
        hdr.addWidget(make_close_button(self))
        root.addLayout(hdr)

        tabs = W.QTabWidget()
        tabs.setStyleSheet(
            "QTabWidget::pane { border: 1px solid #223042; border-radius: 6px; background: #0B1219; }"
            "QTabBar::tab { background: #131C27; color: #94A3B8; padding: 5px 12px; border: 1px solid #223042; border-top-left-radius: 6px; border-top-right-radius: 6px; font-weight: 700; font-size: 9.5px; }"
            "QTabBar::tab:selected { background: #3B0764; color: #EDE9FE; border-color: #7E22CE; }"
        )

        # Tab 1: Cumulative Mistakes + Injected Prompt Block
        t1 = W.QTextEdit()
        t1.setReadOnly(True)
        t1.setStyleSheet("QTextEdit { background: #0B1219; border: 0; color: #E2E8F0; font-size: 10px; padding: 8px; }")
        cum_lines = [
            f"Latest scrap reason: {report.get('latest_reason', '')}",
            f"JSON path: {report.get('json_path', '')}",
            f"Markdown:  {report.get('md_path', '')}",
            "",
            "━━━ CUMULATIVE RECURRING MISTAKES (ACROSS ALL MAX-RETRY FAILURES) ━━━",
        ]
        for idx, m in enumerate(report.get("repeated_mistakes") or [], 1):
            loc = f" [{m.get('location')}]" if m.get("location") else ""
            cum_lines.append(f"{idx}. [{str(m.get('severity', 'med')).upper()} ×{m.get('count', 1)}]{loc}  {m.get('actual', '')}")
            cum_lines.append(f"   Avoid: {m.get('avoidance_rule', '')}")
        cum_lines.append("")
        cum_lines.append("━━━ EXACT ANTI-HALLUCINATION PROMPT INJECTED ON REDO ━━━")
        cum_lines.append(format_scrap_memory_for_prompt(report))
        t1.setPlainText("\n".join(cum_lines))
        tabs.addTab(t1, "Cumulative Summary")

        # Tab 2: Run-by-Run History (keeps every previous max-retry failure + deltas)
        t2 = W.QTextEdit()
        t2.setReadOnly(True)
        t2.setStyleSheet("QTextEdit { background: #0B1219; border: 0; color: #E2E8F0; font-size: 10px; padding: 8px; }")
        hist_lines: list[str] = []
        for r in reversed(list(report.get("runs") or [])):
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(r.get("timestamp") or 0)))
            hist_lines.append(f"═══ SCRAP #{r.get('scrap_run')} — {r.get('endpoint')} ({r.get('model') or 'default'})  @ {ts_str} ═══")
            hist_lines.append(
                f"Tries: {r.get('attempts')}/{r.get('retry_budget')}  •  Bug trend: {r.get('bug_history')}  •  {r.get('reason')}"
            )
            cmp_d = r.get("comparison_with_prev") or {}
            if cmp_d:
                if cmp_d.get("resolved_from_prev"):
                    hist_lines.append(f"  ✓ Resolved since previous scrap ({len(cmp_d['resolved_from_prev'])}):")
                    for txt in cmp_d["resolved_from_prev"]:
                        hist_lines.append(f"      - {txt}")
                if cmp_d.get("persisted_from_prev"):
                    hist_lines.append(f"  ⚠ Persisted from previous scrap ({len(cmp_d['persisted_from_prev'])}):")
                    for txt in cmp_d["persisted_from_prev"]:
                        hist_lines.append(f"      - {txt}")
                if cmp_d.get("new_in_this_run"):
                    hist_lines.append(f"  + New in Scrap #{r.get('scrap_run')} ({len(cmp_d['new_in_this_run'])}):")
                    for txt in cmp_d["new_in_this_run"]:
                        hist_lines.append(f"      - {txt}")
            hist_lines.append("  Mistakes recorded in this run:")
            for m in (r.get("mistakes") or []):
                loc = f" [{m.get('location')}]" if m.get("location") else ""
                hist_lines.append(f"    • [{str(m.get('severity', 'med')).upper()} ×{m.get('count', 1)}]{loc} {m.get('actual', '')}")
            hist_lines.append("")
        t2.setPlainText("\n".join(hist_lines).strip() or "No runs recorded.")
        tabs.addTab(t2, f"Run History ({len(report.get('runs') or [])})")

        # Tab 3: Raw Markdown on disk
        t3 = W.QTextEdit()
        t3.setReadOnly(True)
        t3.setStyleSheet("QTextEdit { background: #0B1219; border: 0; color: #CBD5E1; font-family: monospace; font-size: 9.5px; padding: 8px; }")
        md_p = scrap_report_md_path(workspace, task_id)
        self._md_text = md_p.read_text(encoding="utf-8") if md_p.is_file() else ""
        t3.setPlainText(self._md_text or "Markdown file not found on disk.")
        tabs.addTab(t3, "Markdown File")

        root.addWidget(tabs, 1)

    def _copy_md(self) -> None:
        if self._md_text:
            W.QApplication.clipboard().setText(self._md_text)


class ReplanTaskDialog(FramelessMixin, W.QWidget):
    """Popup triggered after max-retry termination (or via 🧩 Replan button) to pick
    an endpoint that analyzes the failed task + max-retried-failed report and creates
    an optimized replacement task or smaller interdependent subtask breakdown.
    """

    _proposal_ready = C.Signal(dict)
    _proposal_error = C.Signal(str)
    _thinking_chunk = C.Signal(str)

    def __init__(
        self,
        workspace: Path,
        task_id: str,
        endpoints: list[dict[str, str]],
        client: FleetClient,
        initial_guidance: str = "",
        on_applied=None,
        on_redo_as_is=None,
        parent=None,
    ):
        super().__init__(parent)
        self.workspace = workspace
        self.task_id = task_id
        self.client = client
        self._on_applied = on_applied or (lambda: None)
        self._on_redo_as_is = on_redo_as_is or (lambda: None)
        self._proposal: dict[str, Any] | None = None
        self._cancel_evt: threading.Event | None = None
        self._closed = False
        self._spin_idx = 0
        self._t0 = 0.0
        self._active_ep_lbl = ""

        self.setWindowTitle(f"Replan Failed Task — {task_id}")
        self.setAttribute(C.Qt.WA_DeleteOnClose, True)
        self.init_frameless(on_top=True)
        self.resize(740, 600)

        ps = PlanStore(workspace)
        plan = ps.load_plan()
        task = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == task_id), {})
        scrap_rep = load_scrap_report(workspace, task_id)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        root = W.QVBoxLayout(shell)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(9)

        hdr = W.QHBoxLayout()
        tbox = W.QVBoxLayout()
        tbox.setSpacing(2)
        title = W.QLabel(f"Max Retries Reached — Replan Task {task_id}")
        title.setObjectName("title")
        att = int(task.get("attempts") or 0)
        rb = int(task.get("retry_budget") or default_retry_budget(str(task.get("complexity") or "medium")))
        sub = W.QLabel(f"{task.get('title', task_id)}  •  Failed {att}/{rb} attempts")
        sub.setObjectName("subtitle")
        tbox.addWidget(title)
        tbox.addWidget(sub)
        hdr.addLayout(tbox, 1)
        hdr.addWidget(make_close_button(self))
        root.addLayout(hdr)

        # Endpoint selector + optional user guidance
        cfg = W.QFrame()
        cfg.setObjectName("card")
        cl = W.QVBoxLayout(cfg)
        cl.setContentsMargins(10, 8, 10, 8)
        cl.setSpacing(6)

        ep_row = W.QHBoxLayout()
        ep_row.setSpacing(8)
        ep_lbl = W.QLabel("Replan Endpoint:")
        ep_lbl.setStyleSheet("font-weight: 700; color: #E2E8F0;")
        self.ep_combo = W.QComboBox()
        self.ep_combo.setMinimumWidth(220)
        for ep in endpoints:
            self.ep_combo.addItem(ep["label"], ep["id"])
        if self.ep_combo.count() == 0:
            self.ep_combo.addItem("OpenAI GPT", "openai")
            self.ep_combo.addItem("NVIDIA", "nemotron")
            self.ep_combo.addItem("DeepSeek DGX", "deepseek")
            self.ep_combo.addItem("Antigravity (agy)", "agy-cli")
        ep_row.addWidget(ep_lbl)
        ep_row.addWidget(self.ep_combo, 1)
        cl.addLayout(ep_row)

        self.guidance_edit = W.QLineEdit()
        self.guidance_edit.setPlaceholderText(
            "Optional guidance (e.g. 'split into 2 smaller subtasks', 'simplify verify_cmd')..."
        )
        if initial_guidance:
            self.guidance_edit.setText(initial_guidance)
        self.guidance_edit.setStyleSheet(
            "QLineEdit { background: #0B1219; border: 1px solid #334155; border-radius: 5px; color: #F8FAFC; padding: 5px 8px; font-size: 10px; }"
        )
        cl.addWidget(self.guidance_edit)
        root.addWidget(cfg)

        # Live animated status + indeterminate progress bar
        self.status_lbl = W.QLabel("Choose an endpoint and click Analyze & Replan to optimize or split this task.")
        self.status_lbl.setStyleSheet("color: #93C5FD; font-size: 9.5px; font-weight: 700;")
        root.addWidget(self.status_lbl)

        self.busy_bar = W.QProgressBar()
        self.busy_bar.setFixedHeight(6)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setRange(0, 0)  # smooth indeterminate marquee animation
        self.busy_bar.setStyleSheet(
            "QProgressBar { background: #131C27; border: 1px solid #223042; border-radius: 3px; }"
            "QProgressBar::chunk { background: #38BDF8; border-radius: 3px; }"
        )
        self.busy_bar.hide()
        root.addWidget(self.busy_bar)

        # Tabs: Proposal / Context + Live Endpoint Thinking trace
        self.tabs = W.QTabWidget()
        self.tabs.setStyleSheet(
            "QTabWidget::pane { border: 1px solid #223042; border-radius: 6px; background: #0B1219; }"
            "QTabBar::tab { background: #131C27; color: #94A3B8; padding: 4px 12px; border: 1px solid #223042; border-top-left-radius: 6px; border-top-right-radius: 6px; font-weight: 700; font-size: 9.5px; }"
            "QTabBar::tab:selected { background: #1E3A5F; color: #DBEAFE; border-color: #3B82F6; }"
        )

        self.preview = W.QTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setStyleSheet(
            "QTextEdit { background: #0B1219; border: 0; color: #E2E8F0; font-size: 9.5px; padding: 8px; }"
        )
        init_lines = [
            f"Original Task ({task_id}): {task.get('title', '')}",
            f"Instruction: {str(task.get('instruction') or '')[:400]}",
            "",
        ]
        if scrap_rep:
            init_lines.append(f"Max-Retried-Failed Summary ({scrap_rep.get('scrap_count', 1)}× scrapped):")
            for m in (scrap_rep.get("repeated_mistakes") or [])[:6]:
                init_lines.append(f"  • [{str(m.get('severity', 'med')).upper()} ×{m.get('count', 1)}] {m.get('actual', '')}")
        elif task.get("last_error"):
            init_lines.append(f"Last Error: {task.get('last_error')}")
        self.preview.setPlainText("\n".join(init_lines))
        self.tabs.addTab(self.preview, "📋 Replan Proposal")

        self.think_view = W.QTextEdit()
        self.think_view.setReadOnly(True)
        self.think_view.setStyleSheet(
            "QTextEdit { background: #080E14; border: 0; color: #93C5FD; font-family: monospace; font-size: 9px; padding: 8px; }"
        )
        self.think_view.setPlainText("Live endpoint thinking / reasoning will stream here when Analyze & Replan starts…")
        self.think_view.document().setMaximumBlockCount(4000)
        self.tabs.addTab(self.think_view, "🧠 Live Thinking")
        root.addWidget(self.tabs, 1)

        # Action Buttons
        brow = W.QHBoxLayout()
        brow.setSpacing(8)
        self.analyze_btn = W.QPushButton("🧩 Analyze && Replan")
        self.analyze_btn.setStyleSheet(
            "QPushButton { background: #1E3A5F; border: 1px solid #3B82F6; color: #DBEAFE; border-radius: 5px; padding: 5px 12px; font-weight: 700; }"
            "QPushButton:hover { background: #2563EB; color: #FFFFFF; }"
            "QPushButton:disabled { background: #161F2B; border-color: #243040; color: #475569; }"
        )
        self.analyze_btn.clicked.connect(self._on_analyze)

        self.cancel_btn = W.QPushButton("⏹ Cancel")
        self.cancel_btn.setStyleSheet(
            "QPushButton { background: #7F1D1D; border: 1px solid #EF4444; color: #FEE2E2; border-radius: 5px; padding: 5px 10px; font-weight: 700; }"
            "QPushButton:hover { background: #991B1B; }"
        )
        self.cancel_btn.clicked.connect(self._on_cancel)
        self.cancel_btn.hide()

        self.apply_btn = W.QPushButton("✓ Apply Replan to Pipeline")
        self.apply_btn.setObjectName("primary")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._on_apply)

        self.redo_orig_btn = W.QPushButton("⟲ Keep As-Is && Redo")
        self.redo_orig_btn.clicked.connect(self._on_redo_orig)

        brow.addWidget(self.analyze_btn)
        brow.addWidget(self.cancel_btn)
        brow.addWidget(self.apply_btn, 1)
        brow.addWidget(self.redo_orig_btn)
        root.addLayout(brow)

        self._spin_timer = C.QTimer(self)
        self._spin_timer.setInterval(120)
        self._spin_timer.timeout.connect(self._tick_spinner)

        self._proposal_ready.connect(self._show_proposal)
        self._proposal_error.connect(self._show_error)
        self._thinking_chunk.connect(self._append_thinking_chunk)

    def _tick_spinner(self) -> None:
        frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
        ch = frames[self._spin_idx % len(frames)]
        self._spin_idx += 1
        el = int(time.monotonic() - self._t0)
        mm, ss = divmod(el, 60)
        self.status_lbl.setText(f"{ch} Analyzing with {self._active_ep_lbl}… ({mm:02d}:{ss:02d})")

    def _append_thinking_chunk(self, chunk: str) -> None:
        cur = self.think_view.textCursor()
        cur.movePosition(G.QTextCursor.End)
        cur.insertText(chunk)
        self.think_view.setTextCursor(cur)
        sb = self.think_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_cancel(self) -> None:
        if self._cancel_evt is not None:
            self._cancel_evt.set()
        self.cancel_btn.setEnabled(False)
        self.status_lbl.setText("Cancelling replan request…")

    def _on_analyze(self) -> None:
        ep_id = str(self.ep_combo.currentData() or "openai")
        ep_lbl = self.ep_combo.currentText()
        guidance = self.guidance_edit.text().strip()
        self._active_ep_lbl = ep_lbl
        self._t0 = time.monotonic()
        self._spin_idx = 0
        self._cancel_evt = threading.Event()

        self.analyze_btn.setEnabled(False)
        self.apply_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.busy_bar.show()
        self.think_view.clear()
        self.tabs.setCurrentIndex(1)  # switch immediately to 🧠 Live Thinking tab
        self.status_lbl.setStyleSheet("color: #FDE68A; font-size: 9.5px; font-weight: 700;")
        self._tick_spinner()
        self._spin_timer.start()

        cancel_ref = self._cancel_evt

        def _work() -> None:
            def _emit_think(ch: str) -> None:
                if self._closed:
                    return
                try:
                    self._thinking_chunk.emit(ch)
                except RuntimeError:
                    pass

            try:
                res = analyze_and_replan_task(
                    self.workspace,
                    self.task_id,
                    ep_id,
                    client=self.client,
                    user_guidance=guidance,
                    apply_immediately=False,
                    on_thinking=_emit_think,
                    cancel_evt=cancel_ref,
                )
                if not self._closed:
                    try:
                        self._proposal_ready.emit(res)
                    except RuntimeError:
                        pass
            except Exception as exc:
                if not self._closed:
                    try:
                        self._proposal_error.emit(str(exc))
                    except RuntimeError:
                        pass

        threading.Thread(target=_work, daemon=True).start()

    def _show_proposal(self, res: dict[str, Any]) -> None:
        self._spin_timer.stop()
        self.busy_bar.hide()
        self.cancel_btn.hide()
        self._proposal = res
        self.analyze_btn.setEnabled(True)
        self.apply_btn.setEnabled(True)
        n_tasks = len(res.get("tasks") or [])
        strat = "Split into subtasks" if n_tasks > 1 else "Optimized single task"
        self.status_lbl.setText(f"✓ Proposal ready from {res.get('endpoint')} ({res.get('model')}) — {strat} ({n_tasks} task(s))")
        self.status_lbl.setStyleSheet("color: #86EFAC; font-size: 9.5px; font-weight: 700;")

        lines = [
            f"ROOT CAUSE ANALYSIS:\n{res.get('analysis', '')}",
        ]
        warns = list(res.get("replan_warnings") or [])
        if warns:
            lines.append("")
            lines.append("⚠ REPLAN SCOPE / ROUTING WARNINGS:")
            for w in warns:
                lines.append(f"  • {w}")
        lines.extend([
            "",
            f"PROPOSED REPLACEMENT ({n_tasks} task(s)):",
        ])
        for idx, t in enumerate(res.get("tasks") or [], 1):
            deps = ", ".join(t.get("depends_on") or []) or "inherits original upstream"
            files = ", ".join(t.get("target_files") or []) or "—"
            rec_ep = str(t.get("assigned_endpoint") or ((t.get("assigned_endpoints") or [""])[0]) or "inherits previous")
            ep_why = str(t.get("endpoint_reason") or "").strip()
            ep_line = f"{rec_ep} ({ep_why})" if ep_why else rec_ep
            lines.append(f"\n{idx}. [{t.get('id')}] {t.get('title', '')}  (role: {t.get('role', 'coding')}, complexity: {t.get('complexity', 'medium')})")
            lines.append(f"   Endpoint:   {ep_line}")
            lines.append(f"   Depends on: {deps}")
            lines.append(f"   Files:      {files}")
            lines.append(f"   Verify:     {t.get('verify_cmd', '')}")
            lines.append(f"   Instruction: {str(t.get('instruction') or '')[:320]}")
        self.preview.setPlainText("\n".join(lines))
        self.tabs.setCurrentIndex(0)  # show ready proposal

    def _show_error(self, msg: str) -> None:
        self._spin_timer.stop()
        self.busy_bar.hide()
        self.cancel_btn.hide()
        self.analyze_btn.setEnabled(True)
        self.status_lbl.setText(f"Replan stopped: {msg[:160]}")
        self.status_lbl.setStyleSheet("color: #FCA5A5; font-size: 9.5px; font-weight: 700;")

    def _on_apply(self) -> None:
        if not self._proposal:
            return
        ps = PlanStore(self.workspace)
        ps.replace_task_with_subtasks(
            self.task_id,
            self._proposal["tasks"],
            self._proposal.get("checklist") or [],
            replan_summary=str(self._proposal.get("analysis") or ""),
            replan_endpoint=f"{self._proposal.get('endpoint', '')}:{self._proposal.get('model', '')}".strip(":"),
        )
        self._on_applied()
        self.close()

    def _on_redo_orig(self) -> None:
        self._on_redo_as_is()
        self.close()

    def closeEvent(self, event) -> None:
        self._closed = True
        if hasattr(self, "_spin_timer"):
            self._spin_timer.stop()
        if self._cancel_evt is not None:
            self._cancel_evt.set()
        super().closeEvent(event)


class EditTaskPromptDialog(FramelessMixin, W.QWidget):
    """Inline editor to clarify a task's instruction, context_files, or verify_cmd
    directly from the Pipeline Board when diagnosis flags an ambiguous prompt or
    truncated context.
    """

    def __init__(self, workspace: Path, task_id: str, on_saved=None, parent=None):
        super().__init__(parent)
        self.workspace = workspace
        self.task_id = task_id
        self._on_saved = on_saved or (lambda: None)

        self.setWindowTitle(f"Edit Task Prompt — {task_id}")
        self.setAttribute(C.Qt.WA_DeleteOnClose, True)
        self.init_frameless(on_top=True)
        self.resize(680, 520)
        self.setStyleSheet(BOARD_STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        root = W.QVBoxLayout(shell)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        ps = PlanStore(workspace)
        plan = ps.load_plan()
        task = next((t for t in plan.get("tasks", []) if str(t.get("id") or "") == task_id), {})

        hdr = W.QHBoxLayout()
        t_lbl = W.QLabel(f"Edit Prompt & Context — {task_id} ({task.get('title', '')})")
        t_lbl.setObjectName("title")
        hdr.addWidget(t_lbl, 1)
        hdr.addWidget(make_close_button(self))
        root.addLayout(hdr)

        lbl_i = W.QLabel("Task Instruction:")
        lbl_i.setStyleSheet("font-weight: 700; color: #CBD5E1; font-size: 10px;")
        root.addWidget(lbl_i)
        self.instr_edit = W.QTextEdit()
        self.instr_edit.setPlainText(str(task.get("instruction") or ""))
        self.instr_edit.setStyleSheet(
            "QTextEdit { background: #0B1219; border: 1px solid #334155; border-radius: 6px; color: #F8FAFC; font-size: 10px; padding: 6px; }"
        )
        root.addWidget(self.instr_edit, 1)

        lbl_c = W.QLabel("Context Files (comma-separated relative paths):")
        lbl_c.setStyleSheet("font-weight: 700; color: #CBD5E1; font-size: 10px;")
        root.addWidget(lbl_c)
        self.ctx_edit = W.QLineEdit(", ".join(task.get("context_files") or []))
        self.ctx_edit.setStyleSheet(
            "QLineEdit { background: #0B1219; border: 1px solid #334155; border-radius: 5px; color: #F8FAFC; padding: 5px 8px; font-size: 10px; }"
        )
        root.addWidget(self.ctx_edit)

        lbl_v = W.QLabel("Verification Command (verify_cmd):")
        lbl_v.setStyleSheet("font-weight: 700; color: #CBD5E1; font-size: 10px;")
        root.addWidget(lbl_v)
        self.vcmd_edit = W.QLineEdit(str(task.get("verify_cmd") or ""))
        self.vcmd_edit.setStyleSheet(
            "QLineEdit { background: #0B1219; border: 1px solid #334155; border-radius: 5px; color: #F8FAFC; padding: 5px 8px; font-size: 10px; font-family: monospace; }"
        )
        root.addWidget(self.vcmd_edit)

        brow = W.QHBoxLayout()
        brow.addStretch(1)
        cancel_b = W.QPushButton("Cancel")
        cancel_b.clicked.connect(self.close)
        save_b = W.QPushButton("✓ Save Prompt Changes")
        save_b.setObjectName("primary")
        save_b.clicked.connect(self._save)
        brow.addWidget(cancel_b)
        brow.addWidget(save_b)
        root.addLayout(brow)

    def _save(self) -> None:
        ps = PlanStore(self.workspace)
        ctx_list = [p.strip() for p in self.ctx_edit.text().split(",") if p.strip()]
        ps.update_task(
            self.task_id,
            instruction=self.instr_edit.toPlainText().strip(),
            context_files=ctx_list,
            verify_cmd=self.vcmd_edit.text().strip(),
            diagnosis_alert="",
            context_warning="",
        )
        self._on_saved()
        self.close()


class PlanAnalysisDialog(FramelessMixin, W.QWidget):
    """Planning Analysis Mode viewer comparing `.fleet/plan.json` against live
    `CAPABILITIES.json` & Fleet setup capabilities.
    """

    _report_ready = C.Signal(dict)
    _report_error = C.Signal(str)

    def __init__(self, workspace: Path, client: FleetClient, on_applied=None, parent=None):
        super().__init__(parent)
        self.workspace = workspace
        self.client = client
        self._on_applied = on_applied or (lambda: None)
        self._last_report: dict[str, Any] = {}
        self._closed = False

        self.setWindowTitle("Planning Analysis Mode — Capability Audit")
        self.setAttribute(C.Qt.WA_DeleteOnClose, True)
        self.init_frameless(on_top=True)
        self.resize(740, 560)
        self.setStyleSheet(BOARD_STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        root = W.QVBoxLayout(shell)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        hdr = W.QHBoxLayout()
        t_lbl = W.QLabel("🧠 Planning Analysis — Setup Capabilities vs. Plan")
        t_lbl.setObjectName("title")
        hdr.addWidget(t_lbl, 1)
        hdr.addWidget(make_close_button(self))
        root.addLayout(hdr)

        self.status_lbl = W.QLabel("Running capability audit...")
        self.status_lbl.setStyleSheet("color: #93C5FD; font-size: 10px; font-weight: 700;")
        root.addWidget(self.status_lbl)

        self.out_view = W.QTextEdit()
        self.out_view.setReadOnly(True)
        self.out_view.setStyleSheet(
            "QTextEdit { background: #0B1219; border: 1px solid #223042; border-radius: 6px; color: #E2E8F0; font-family: monospace; font-size: 9.5px; padding: 8px; }"
        )
        root.addWidget(self.out_view, 1)

        brow = W.QHBoxLayout()
        self.llm_btn = W.QPushButton("Run AI Refinement Analysis")
        self.llm_btn.clicked.connect(lambda: self._run(use_llm=True, auto_apply=False))
        self.apply_btn = W.QPushButton("✓ Apply Recommended Routing")
        self.apply_btn.setObjectName("primary")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(lambda: self._run(use_llm=False, auto_apply=True))
        close_b = W.QPushButton("Close")
        close_b.clicked.connect(self.close)
        brow.addWidget(self.llm_btn)
        brow.addWidget(self.apply_btn)
        brow.addStretch(1)
        brow.addWidget(close_b)
        root.addLayout(brow)

        self._report_ready.connect(self._show_report)
        self._report_error.connect(self._show_err)
        self._run(use_llm=False, auto_apply=False)

    def _run(self, use_llm: bool, auto_apply: bool) -> None:
        self.status_lbl.setText("Analyzing plan with AI..." if use_llm else "Auditing plan against CAPABILITIES.json...")
        self.llm_btn.setEnabled(False)
        self.apply_btn.setEnabled(False)

        def _work() -> None:
            try:
                from mcp_server.plan_analyzer import analyze_and_refine_plan
                st = self.client.store.read()
                rep = analyze_and_refine_plan(
                    self.workspace,
                    client=self.client,
                    endpoint_id=str(st.get("replan_endpoint") or "auto"),
                    model_override=str(st.get("replan_model") or ""),
                    use_llm=use_llm,
                    auto_apply_refinements=auto_apply,
                )
                if not self._closed:
                    try:
                        self._report_ready.emit(rep)
                    except RuntimeError:
                        pass
            except Exception as exc:
                if not self._closed:
                    try:
                        self._report_error.emit(str(exc))
                    except RuntimeError:
                        pass

        threading.Thread(target=_work, daemon=True).start()

    def closeEvent(self, event) -> None:
        self._closed = True
        super().closeEvent(event)

    def _show_report(self, rep: dict[str, Any]) -> None:
        self._last_report = rep
        score = int(rep.get("feasibility_score") or 0)
        col = "#86EFAC" if score >= 80 else ("#FDE68A" if score >= 55 else "#FCA5A5")
        self.status_lbl.setText(
            f"Feasibility Score: {score}/100  •  {rep.get('high_count', 0)} high · {rep.get('medium_count', 0)} medium finding(s)"
            + (f"  •  {rep.get('refined_note')}" if rep.get("refined_applied") else "")
        )
        self.status_lbl.setStyleSheet(f"color: {col}; font-size: 10px; font-weight: 700;")
        md_p = Path(str(rep.get("report_path") or ""))
        self.out_view.setPlainText(md_p.read_text(encoding="utf-8") if md_p.is_file() else str(rep))
        self.llm_btn.setEnabled(True)
        self.apply_btn.setEnabled(bool(rep.get("recommended_routes")))
        if rep.get("refined_applied"):
            self._on_applied()

    def _show_err(self, msg: str) -> None:
        self.status_lbl.setText(f"Analysis failed: {msg[:160]}")
        self.status_lbl.setStyleSheet("color: #FCA5A5; font-size: 10px; font-weight: 700;")
        self.llm_btn.setEnabled(True)
