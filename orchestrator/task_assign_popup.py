#!/usr/bin/env python3
"""Standalone Drag-and-Drop Role & Endpoint Assignment Popup for OpenCode Fleet v2.

Prompts when Planning Mode (`fleet-plan`) finishes saving `.fleet/plan.json`
and requires the user to designate which endpoint(s) handle each task before
Execution Mode (`fleet-execute`) begins.

Supports:
  - Drag-and-drop endpoint chips (DeepSeek, Nemotron, OpenAI, Antigravity,
    and all online + enabled ZeroTier Ollama nodes) into empty-by-default slots.
  - Multiple endpoints per task (click `×` to remove a chip).
  - Click-to-select fallback (click an endpoint chip, then click a task slot).
  - Partial batch execution (check e.g. 2 of 5 tasks → Execute Selected (2),
    leaving remaining tasks pending for the next assignment round).
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.antigravity_bridge import sdk_status as agy_sdk_status
from mcp_server.planner import PlanStore, ROLE_LABELS
from orchestrator.fleet_client import FleetClient, sync_agent_to_opencode

MIME_ENDPOINT = "application/x-fleet-endpoint"

ROLE_COLORS: dict[str, tuple[str, str]] = {
    "coding": ("#1E3A8A", "#BFDBFE"),
    "graphics": ("#701A75", "#F5D0FE"),
    "math": ("#14532D", "#86EFAC"),
    "research": ("#0E4F6E", "#7DD3FC"),
    "analyzer": ("#4C1D95", "#DDD6FE"),
    "cad": ("#78350F", "#FDE68A"),
    "pcb": ("#7C2D12", "#FED7AA"),
    "general": ("#1E293B", "#CBD5E1"),
}

ENDPOINT_COLORS: dict[str, str] = {
    "deepseek": "#38BDF8",
    "nemotron": "#91CF42",
    "openai": "#A78BFA",
    "antigravity": "#22D3EE",
    "ollama": "#34D399",
}

POPUP_STYLE = """
QWidget { color: #E2E8F0; font-family: Ubuntu Sans, Sans-Serif; font-size: 11px; }
QFrame#shell { background: #0E141B; border: 1.5px solid #334155; border-radius: 12px; }
QFrame#section { background: #131C27; border: 1px solid #223042; border-radius: 8px; }
QFrame#taskRow { background: #111923; border: 1px solid #223042; border-radius: 8px; }
QLabel { background: transparent; border: 0; }
QScrollArea { background: transparent; border: 0; }
QPushButton { background: #1E293B; border: 1px solid #334155; color: #E2E8F0; border-radius: 6px; padding: 5px 12px; font-weight: 700; }
QPushButton:hover { background: #2A3A4F; border-color: #60A5FA; }
QPushButton#primary { background: #14532D; border: 1.5px solid #22C55E; color: #ECFDF5; }
QPushButton#primary:hover { background: #166534; }
QPushButton#primary:disabled { background: #161F2B; border-color: #243040; color: #475569; }
"""


def collect_available_endpoints(client: FleetClient) -> list[dict[str, str]]:
    """Return all online & Configure-enabled endpoints (Online + Local ZeroTier)."""
    state = client.store.read()
    en_online = state.get("enabled_online_endpoints") or {}
    eps: list[dict[str, str]] = []
    for eid, label, kind in (
        ("nemotron", "Nemotron", "nemotron"),
        ("openai", "OpenAI GPT", "openai"),
        ("deepseek", "DeepSeek DGX", "deepseek"),
    ):
        if en_online.get(eid, True):
            eps.append({"id": eid, "label": label, "kind": kind})
    if en_online.get("antigravity", True):
        try:
            agy = agy_sdk_status()
            if agy.get("available"):
                eps.append({"id": "agy-cli", "label": "Antigravity (agy)", "kind": "antigravity"})
        except Exception:
            pass
    try:
        for n in client.get_all_nodes():
            if n.get("online") and n.get("enabled_by_user"):
                nid = str(n.get("id") or "")
                label = str(n.get("name") or nid)
                eps.append({"id": nid, "label": label, "kind": "ollama"})
    except Exception:
        pass
    return eps


class DraggableEndpointChip(W.QFrame):
    """Palette chip that can be dragged into any task slot (or clicked to select)."""

    clicked = C.Signal(str, str, str)

    def __init__(self, ep_id: str, label: str, kind: str, parent=None):
        super().__init__(parent)
        self.ep_id = ep_id
        self.label = label
        self.kind = kind
        self._accent = ENDPOINT_COLORS.get(kind, "#34D399")
        self._selected = False
        self._drag_start: C.QPoint | None = None

        self.setCursor(C.Qt.OpenHandCursor)
        self.setObjectName("epChip")
        lay = W.QHBoxLayout(self)
        lay.setContentsMargins(8, 4, 8, 4)
        lay.setSpacing(4)
        dot = W.QLabel("●")
        dot.setStyleSheet(f"color: {self._accent}; font-size: 9px; border: 0; background: transparent;")
        txt = W.QLabel(label)
        txt.setStyleSheet("color: #F8FAFC; font-weight: 700; font-size: 10px; border: 0; background: transparent;")
        lay.addWidget(dot)
        lay.addWidget(txt)
        self.set_selected(False)

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        bg = "#1E3A5F" if selected else "#0F172A"
        bw = "2px" if selected else "1px"
        self.setStyleSheet(
            f"QFrame#epChip {{ background: {bg}; border: {bw} solid {self._accent}; border-radius: 12px; }}"
        )

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton:
            self._drag_start = event.position().toPoint()
            self.clicked.emit(self.ep_id, self.label, self.kind)

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if not (event.buttons() & C.Qt.LeftButton) or self._drag_start is None:
            return
        if (event.position().toPoint() - self._drag_start).manhattanLength() < W.QApplication.startDragDistance():
            return
        drag = G.QDrag(self)
        mime = C.QMimeData()
        payload = json.dumps({"id": self.ep_id, "label": self.label, "kind": self.kind}).encode("utf-8")
        mime.setData(MIME_ENDPOINT, payload)
        drag.setMimeData(mime)
        drag.setPixmap(self.grab())
        drag.exec(C.Qt.CopyAction)


class EndpointDropSlot(W.QFrame):
    """Drop zone inside each task row holding 0, 1, or multiple assigned endpoints."""

    changed = C.Signal()
    clicked_empty = C.Signal(object)

    def __init__(self, label_lookup: dict[str, tuple[str, str]], parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setObjectName("dropSlot")
        self._label_lookup = label_lookup
        self.assigned: list[str] = []
        self.setMinimumHeight(34)

        self._lay = W.QHBoxLayout(self)
        self._lay.setContentsMargins(6, 4, 6, 4)
        self._lay.setSpacing(5)
        self._set_idle_style(False)
        self._rebuild()

    def _set_idle_style(self, hovering: bool) -> None:
        border = "#38BDF8" if hovering else ("#334155" if self.assigned else "#475569")
        bstyle = "solid" if self.assigned or hovering else "dashed"
        bg = "#16263A" if hovering else "#0B1219"
        self.setStyleSheet(f"QFrame#dropSlot {{ background: {bg}; border: 1.5px {bstyle} {border}; border-radius: 7px; }}")

    def set_endpoints(self, ep_ids: list[str]) -> None:
        # Strictly ONE endpoint per task (same endpoint may be used on multiple tasks in series)
        self.assigned = [e for e in ep_ids if e][:1]
        self._rebuild()
        self.changed.emit()

    def add_endpoint(self, ep_id: str) -> None:
        if ep_id:
            self.assigned = [ep_id]
            self._rebuild()
            self.changed.emit()

    def remove_endpoint(self, ep_id: str) -> None:
        if ep_id in self.assigned:
            self.assigned.remove(ep_id)
            self._rebuild()
            self.changed.emit()

    def _rebuild(self) -> None:
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not self.assigned:
            hint = W.QLabel("Drop 1 endpoint here…")
            hint.setStyleSheet("color: #64748B; font-size: 9.5px; font-style: italic; border: 0; background: transparent;")
            self._lay.addWidget(hint)
            self._lay.addStretch(1)
            self._set_idle_style(False)
            return

        for ep_id in self.assigned:
            label, kind = self._label_lookup.get(ep_id, (ep_id, "ollama"))
            accent = ENDPOINT_COLORS.get(kind, "#34D399")
            pill = W.QFrame()
            pill.setObjectName("assignedPill")
            pill.setStyleSheet(
                f"QFrame#assignedPill {{ background: #162232; border: 1px solid {accent}; border-radius: 10px; }}"
            )
            pl = W.QHBoxLayout(pill)
            pl.setContentsMargins(6, 2, 4, 2)
            pl.setSpacing(4)
            lbl = W.QLabel(label)
            lbl.setStyleSheet("color: #F8FAFC; font-size: 9.5px; font-weight: 700; border: 0;")
            rm = W.QPushButton("×")
            rm.setFixedSize(16, 16)
            rm.setStyleSheet(
                "QPushButton { background: transparent; border: 0; color: #94A3B8; font-weight: 700; padding: 0; }"
                "QPushButton:hover { color: #F87171; }"
            )
            rm.clicked.connect(lambda _=False, eid=ep_id: self.remove_endpoint(eid))
            pl.addWidget(lbl)
            pl.addWidget(rm)
            self._lay.addWidget(pill)
        self._lay.addStretch(1)
        self._set_idle_style(False)

    def dragEnterEvent(self, event: G.QDragEnterEvent) -> None:
        if event.mimeData().hasFormat(MIME_ENDPOINT):
            self._set_idle_style(True)
            event.acceptProposedAction()

    def dragLeaveEvent(self, _event: G.QDragLeaveEvent) -> None:
        self._set_idle_style(False)

    def dropEvent(self, event: G.QDropEvent) -> None:
        self._set_idle_style(False)
        if not event.mimeData().hasFormat(MIME_ENDPOINT):
            return
        try:
            data = json.loads(bytes(event.mimeData().data(MIME_ENDPOINT)).decode("utf-8"))
            ep_id = str(data.get("id") or "")
            if ep_id:
                self.add_endpoint(ep_id)
                event.acceptProposedAction()
        except Exception:
            pass

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton:
            self.clicked_empty.emit(self)


class TaskAssignPopup(W.QWidget):
    """Standalone popup for user role/endpoint assignment before `fleet-execute`."""

    execution_ready = C.Signal(list)

    def __init__(
        self,
        plan_path: str | Path,
        client: FleetClient | None = None,
        endpoints: list[dict[str, str]] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.plan_path = Path(plan_path)
        self.ws_dir = self.plan_path.parent.parent
        self.store = PlanStore(self.ws_dir)
        self.client = client or FleetClient()
        self.endpoints = endpoints if endpoints is not None else collect_available_endpoints(self.client)
        self._label_lookup = {e["id"]: (e["label"], e["kind"]) for e in self.endpoints}
        self._selected_ep: str = ""
        self._chips: list[DraggableEndpointChip] = []
        self._rows: list[tuple[str, W.QCheckBox, EndpointDropSlot]] = []

        self.setWindowTitle("Fleet-Control — Assign Endpoints to Tasks")
        self.setWindowFlags(C.Qt.Window | C.Qt.WindowStaysOnTopHint)
        self.resize(760, 520)
        self.setStyleSheet(POPUP_STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        lay = W.QVBoxLayout(shell)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        plan = self.store.load_plan()
        pending = self.store.pending_tasks()

        # Header
        hdr = W.QHBoxLayout()
        title_box = W.QVBoxLayout()
        title_box.setSpacing(2)
        title = W.QLabel(f"Assign Agents — {plan.get('title', 'Fleet Plan')}")
        title.setStyleSheet("font-size: 14px; font-weight: 700; color: #F8FAFC;")
        sub = W.QLabel(
            f"{len(pending)} pending task(s) • Drag (or click) endpoints into slots. "
            "Check a subset to run first, or run all assigned."
        )
        sub.setStyleSheet("font-size: 10px; color: #94A3B8;")
        title_box.addWidget(title)
        title_box.addWidget(sub)
        hdr.addLayout(title_box, 1)

        close_btn = W.QPushButton("Close")
        close_btn.clicked.connect(self.close)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        # Endpoint Palette
        pal_frame = W.QFrame()
        pal_frame.setObjectName("section")
        pal_outer = W.QVBoxLayout(pal_frame)
        pal_outer.setContentsMargins(10, 7, 10, 8)
        pal_outer.setSpacing(5)
        pal_lbl = W.QLabel("AVAILABLE ONLINE & ENABLED ENDPOINTS (drag into task slots below)")
        pal_lbl.setStyleSheet("font-size: 9px; font-weight: 700; color: #94A3B8; letter-spacing: 0.5px;")
        pal_outer.addWidget(pal_lbl)

        chips_row = W.QHBoxLayout()
        chips_row.setSpacing(6)
        for ep in self.endpoints:
            chip = DraggableEndpointChip(ep["id"], ep["label"], ep["kind"])
            chip.clicked.connect(self._on_select_chip)
            self._chips.append(chip)
            chips_row.addWidget(chip)
        chips_row.addStretch(1)
        pal_outer.addLayout(chips_row)
        lay.addWidget(pal_frame)

        # Scrollable Task Rows
        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(W.QFrame.NoFrame)
        scroll.viewport().setStyleSheet("background: transparent;")
        list_host = W.QWidget()
        list_host.setStyleSheet("background: transparent;")
        list_lay = W.QVBoxLayout(list_host)
        list_lay.setContentsMargins(0, 0, 4, 0)
        list_lay.setSpacing(7)

        passed_ids = {str(t.get("id") or "") for t in plan.get("tasks", []) if str(t.get("status") or "").lower() == "passed"}

        for t in pending:
            tid = str(t.get("id") or "")
            role = str(t.get("role") or "coding").lower()
            role_label = ROLE_LABELS.get(role, role.title())
            rbg, rfg = ROLE_COLORS.get(role, ("#1E293B", "#CBD5E1"))
            skills = ", ".join(t.get("skills_needed") or []) or "general"
            deps = [str(d) for d in (t.get("depends_on") or []) if str(d)]
            unmet_deps = [d for d in deps if d not in passed_ids]

            row = W.QFrame()
            row.setObjectName("taskRow")
            rl = W.QHBoxLayout(row)
            rl.setContentsMargins(10, 8, 10, 8)
            rl.setSpacing(10)

            cb = W.QCheckBox()
            cb.setChecked(bool(t.get("assigned_endpoints")) and not unmet_deps)
            if unmet_deps:
                cb.setEnabled(False)
                cb.setToolTip(f"Blocked until dependency task(s) pass: {', '.join(unmet_deps)}")
            cb.stateChanged.connect(self._refresh_footer)
            rl.addWidget(cb)

            info = W.QVBoxLayout()
            info.setSpacing(3)
            top = W.QHBoxLayout()
            top.setSpacing(6)
            name_lbl = W.QLabel(f"{tid}  {t.get('title', tid)}")
            name_lbl.setStyleSheet("font-weight: 700; font-size: 11px; color: #F8FAFC;")
            role_badge = W.QLabel(role_label.upper())
            role_badge.setStyleSheet(
                f"background: {rbg}; color: {rfg}; border-radius: 4px; padding: 1px 6px; font-size: 8.5px; font-weight: 700;"
            )
            top.addWidget(name_lbl)
            top.addWidget(role_badge)
            if unmet_deps:
                dep_badge = W.QLabel(f"WAIT: {', '.join(unmet_deps)}")
                dep_badge.setStyleSheet(
                    "background: #78350F; color: #FDE68A; border-radius: 4px; padding: 1px 5px; font-size: 8px; font-weight: 700;"
                )
                top.addWidget(dep_badge)
            top.addStretch(1)
            skill_lbl = W.QLabel(f"Skills: {skills}" + (f"  •  Depends on: {', '.join(deps)}" if deps else ""))
            skill_lbl.setStyleSheet("font-size: 9.5px; color: #94A3B8;")
            info.addLayout(top)
            info.addWidget(skill_lbl)
            rl.addLayout(info, 2)

            slot = EndpointDropSlot(self._label_lookup)
            existing_eps = list(t.get("assigned_endpoints") or [])
            if existing_eps:
                slot.set_endpoints(existing_eps)
            slot.changed.connect(lambda c=cb, s=slot: self._on_slot_changed(c, s))
            slot.clicked_empty.connect(self._on_slot_clicked)
            rl.addWidget(slot, 3)

            self._rows.append((tid, cb, slot))
            list_lay.addWidget(row)

        list_lay.addStretch(1)
        scroll.setWidget(list_host)
        lay.addWidget(scroll, 1)

        # Footer
        self.status_lbl = W.QLabel("")
        self.status_lbl.setStyleSheet("color: #93C5FD; font-size: 10px;")
        lay.addWidget(self.status_lbl)

        ftr = W.QHBoxLayout()
        ftr.setSpacing(8)
        sel_all = W.QPushButton("Select Assigned")
        sel_all.clicked.connect(self._select_all_assigned)
        clear_btn = W.QPushButton("Clear All Slots")
        clear_btn.clicked.connect(self._clear_all_slots)
        save_btn = W.QPushButton("Save Assignments")
        save_btn.clicked.connect(self._save_only)
        self.exec_btn = W.QPushButton("Execute Selected (0)")
        self.exec_btn.setObjectName("primary")
        self.exec_btn.clicked.connect(self._execute_selected)

        ftr.addWidget(sel_all)
        ftr.addWidget(clear_btn)
        ftr.addStretch(1)
        ftr.addWidget(save_btn)
        ftr.addWidget(self.exec_btn)
        lay.addLayout(ftr)
        self._refresh_footer()

    def _on_select_chip(self, ep_id: str, _label: str, _kind: str) -> None:
        self._selected_ep = "" if self._selected_ep == ep_id else ep_id
        for chip in self._chips:
            chip.set_selected(chip.ep_id == self._selected_ep)
        if self._selected_ep:
            self.status_lbl.setText(f"Selected '{self._selected_ep}' — click any task slot to assign (or drag directly).")
        else:
            self.status_lbl.setText("")

    def _on_slot_clicked(self, slot: EndpointDropSlot) -> None:
        if self._selected_ep:
            slot.add_endpoint(self._selected_ep)

    def _on_slot_changed(self, cb: W.QCheckBox, slot: EndpointDropSlot) -> None:
        if not cb.isEnabled():
            self._refresh_footer()
            return
        if slot.assigned and not cb.isChecked():
            cb.setChecked(True)
        elif not slot.assigned and cb.isChecked():
            cb.setChecked(False)
        self._refresh_footer()

    def _select_all_assigned(self) -> None:
        for _tid, cb, slot in self._rows:
            cb.setChecked(bool(slot.assigned) and cb.isEnabled())
        self._refresh_footer()

    def _clear_all_slots(self) -> None:
        for _tid, cb, slot in self._rows:
            slot.set_endpoints([])
            cb.setChecked(False)
        self._refresh_footer()

    def _collect_assignments(self) -> tuple[dict[str, list[str]], list[str]]:
        assignments: dict[str, list[str]] = {}
        selected_ids: list[str] = []
        for tid, cb, slot in self._rows:
            assignments[tid] = list(slot.assigned)
            if cb.isChecked():
                selected_ids.append(tid)
        return assignments, selected_ids

    def _refresh_footer(self) -> None:
        _asgn, selected = self._collect_assignments()
        ready_count = sum(1 for tid in selected if _asgn.get(tid))
        self.exec_btn.setText(f"Execute Selected ({ready_count})")
        self.exec_btn.setEnabled(ready_count > 0)

    def _save_only(self) -> None:
        assignments, selected = self._collect_assignments()
        self.store.save_assignments(assignments, selected_task_ids=selected)
        self.status_lbl.setText(f"Saved assignments to {self.plan_path}")

    def _execute_selected(self) -> None:
        assignments, selected = self._collect_assignments()
        missing = [tid for tid in selected if not assignments.get(tid)]
        if missing:
            self.status_lbl.setText(f"Assign at least one endpoint to: {', '.join(missing)}")
            return
        if not selected:
            self.status_lbl.setText("Check at least one task to execute.")
            return
        self.store.save_assignments(assignments, selected_task_ids=selected)
        self.client.store.update(active_mode="execute", next_mode_hint="execute")
        sync_agent_to_opencode("fleet-execute")
        try:
            W.QApplication.clipboard().setText("go")
        except Exception:
            pass
        self.execution_ready.emit(selected)
        self.close()
