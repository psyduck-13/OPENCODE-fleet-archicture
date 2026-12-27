#!/usr/bin/env python3
"""Standalone GUI view for the active `.fleet/plan.json` tasks, descriptions, and skills."""
from __future__ import annotations

from pathlib import Path
import sys

from PySide6 import QtCore as C, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.planner import ROLE_LABELS
from orchestrator.state import FleetStateStore, load_json_safe
from orchestrator.task_assign_popup import POPUP_STYLE, ROLE_COLORS


class PlanViewWindow(W.QWidget):
    """Displays tasks created in `fleet-plan` with short descriptions, role badges, and skills."""

    def __init__(self, store: FleetStateStore | None = None, plan_path: str | Path = "", parent=None):
        super().__init__(parent)
        self.store = store or FleetStateStore()
        self._explicit_plan = str(plan_path or "")

        self.setWindowTitle("Fleet-Control — Active Plan")
        self.setWindowFlags(C.Qt.Window | C.Qt.WindowStaysOnTopHint)
        self.resize(740, 480)
        self.setStyleSheet(POPUP_STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        lay = W.QVBoxLayout(shell)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        hdr = W.QHBoxLayout()
        tbox = W.QVBoxLayout()
        tbox.setSpacing(2)
        self.title_lbl = W.QLabel("Active Plan")
        self.title_lbl.setStyleSheet("font-size: 14px; font-weight: 700; color: #F8FAFC;")
        self.sub_lbl = W.QLabel("")
        self.sub_lbl.setStyleSheet("font-size: 10px; color: #94A3B8;")
        tbox.addWidget(self.title_lbl)
        tbox.addWidget(self.sub_lbl)
        hdr.addLayout(tbox, 1)
        ref_btn = W.QPushButton("↻ Refresh")
        ref_btn.clicked.connect(self.refresh)
        close_btn = W.QPushButton("Close")
        close_btn.clicked.connect(self.close)
        hdr.addWidget(ref_btn)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(W.QFrame.NoFrame)
        scroll.viewport().setStyleSheet("background: transparent;")
        self._host = W.QWidget()
        self._host.setStyleSheet("background: transparent;")
        self._list = W.QVBoxLayout(self._host)
        self._list.setContentsMargins(0, 0, 4, 0)
        self._list.setSpacing(7)
        scroll.setWidget(self._host)
        lay.addWidget(scroll, 1)

        self.refresh()

    def refresh(self) -> None:
        while self._list.count():
            item = self._list.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        p_str = self._explicit_plan or str(self.store.read().get("active_plan_path") or "").strip()
        if not p_str or not Path(p_str).is_file():
            self.title_lbl.setText("No Active Plan")
            self.sub_lbl.setText("Run fleet-plan in OpenCode to generate .fleet/plan.json.")
            return

        plan = load_json_safe(Path(p_str), {})
        tasks = list(plan.get("tasks") or [])
        self.title_lbl.setText(str(plan.get("title") or "Untitled Plan"))
        self.sub_lbl.setText(
            f"Planning model: {plan.get('master', '—')}  •  {len(tasks)} task(s)  •  Status: {str(plan.get('status', 'planned')).upper()}"
        )

        for t in tasks:
            role = str(t.get("role") or "coding").lower()
            rlabel = ROLE_LABELS.get(role, role.title()).upper()
            rbg, rfg = ROLE_COLORS.get(role, ("#1E293B", "#CBD5E1"))
            skills = ", ".join(t.get("skills_needed") or []) or "general"
            files = ", ".join(t.get("target_files") or []) or "—"
            desc = str(t.get("instruction") or "").strip().replace("\n", " ")[:180]

            card = W.QFrame()
            card.setObjectName("taskRow")
            cl = W.QVBoxLayout(card)
            cl.setContentsMargins(10, 8, 10, 8)
            cl.setSpacing(3)

            top = W.QHBoxLayout()
            nl = W.QLabel(f"{t.get('id', '')}  {t.get('title', '')}".strip())
            nl.setStyleSheet("font-weight: 700; font-size: 11px; color: #F8FAFC;")
            badge = W.QLabel(rlabel)
            badge.setStyleSheet(
                f"background: {rbg}; color: {rfg}; border-radius: 4px; padding: 1px 6px; font-size: 8.5px; font-weight: 700;"
            )
            top.addWidget(nl)
            top.addWidget(badge)
            top.addStretch(1)
            cl.addLayout(top)

            if desc:
                dl = W.QLabel(desc)
                dl.setWordWrap(True)
                dl.setStyleSheet("font-size: 9.5px; color: #CBD5E1;")
                cl.addWidget(dl)

            meta = W.QLabel(f"Skills: {skills}  •  File(s): {files}")
            meta.setStyleSheet("font-size: 9px; color: #94A3B8;")
            cl.addWidget(meta)
            self._list.addWidget(card)

        self._list.addStretch(1)
