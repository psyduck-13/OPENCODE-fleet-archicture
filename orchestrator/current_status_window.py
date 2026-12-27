#!/usr/bin/env python3
"""GUI Current-Status Window for OpenCode Fleet v2.

Reads `.fleet/plan.json` across one or multiple tracked sessions/projects and
renders:
  - Session selector dropdown (when multiple plans exist)
  - Overall progress bar (completed tasks + verified checks)
  - Tasks table with progress/status bar, role, endpoints, tries, tag, and explanation
  - Checks/Validation table with status tag and evidence/failure explanation
Auto-refreshes every 2s so users can watch live progress outside OpenCode.
"""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.status_report import format_check_tag, format_task_tag
from orchestrator.state import FleetStateStore, load_json_safe

STYLE = """
QWidget { color: #E2E8F0; font-family: Ubuntu Sans, Sans-Serif; font-size: 11px; }
QFrame#shell { background: #0E141B; border: 1.5px solid #334155; border-radius: 12px; }
QLabel { background: transparent; border: 0; }
QComboBox { background: #131C27; border: 1px solid #334155; border-radius: 6px; padding: 3px 8px; color: #F8FAFC; }
QProgressBar { background: #131C27; border: 1px solid #223042; border-radius: 6px; text-align: center; color: #F8FAFC; font-weight: 700; font-size: 10px; min-height: 18px; }
QProgressBar::chunk { background: #22C55E; border-radius: 5px; }
QTableWidget { background: #111923; border: 1px solid #223042; border-radius: 8px; gridline-color: #1E293B; color: #E2E8F0; font-size: 10px; }
QHeaderView::section { background: #162232; color: #94A3B8; border: 0; border-bottom: 1px solid #223042; padding: 5px 6px; font-weight: 700; font-size: 9.5px; }
QPushButton { background: #1E293B; border: 1px solid #334155; color: #E2E8F0; border-radius: 6px; padding: 4px 10px; font-weight: 700; }
QPushButton:hover { background: #2A3A4F; border-color: #60A5FA; }
"""


def _task_progress_value(status: str) -> int:
    st = status.lower()
    if st == "passed":
        return 100
    if st == "running":
        return 55
    if st in ("verify_failed", "missing_files", "failed", "error", "escalate_to_master", "escalated_to_master", "aborted"):
        return 75
    return 0


def _task_bar_color(status: str) -> str:
    st = status.lower()
    if st == "passed":
        return "#22C55E"
    if st == "running":
        return "#38BDF8"
    if st in ("verify_failed", "missing_files", "failed", "error", "escalate_to_master", "escalated_to_master", "aborted"):
        return "#EF4444"
    return "#334155"


class CurrentStatusWindow(W.QWidget):
    """Live GUI view of project plans, tasks, retries, bugs, and verification evidence."""

    def __init__(self, store: FleetStateStore | None = None, plan_paths: list[str] | None = None, parent=None):
        super().__init__(parent)
        self.store = store or FleetStateStore()
        self._explicit_plans = list(plan_paths) if plan_paths is not None else None
        self._current_path = ""

        self.setWindowTitle("Fleet-Control — Current Status & Task Report")
        self.setWindowFlags(C.Qt.Window | C.Qt.WindowStaysOnTopHint)
        self.resize(860, 560)
        self.setStyleSheet(STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        lay = W.QVBoxLayout(shell)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        hdr = W.QHBoxLayout()
        title = W.QLabel("Current Status — Plan, Tasks & Analysis")
        title.setStyleSheet("font-size: 14px; font-weight: 700; color: #F8FAFC;")
        hdr.addWidget(title)
        hdr.addStretch(1)
        self.session_combo = W.QComboBox()
        self.session_combo.setMinimumWidth(260)
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        hdr.addWidget(self.session_combo)
        ref_btn = W.QPushButton("↻ Refresh")
        ref_btn.clicked.connect(self.refresh)
        hdr.addWidget(ref_btn)
        close_btn = W.QPushButton("Close")
        close_btn.clicked.connect(self.close)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        self.summary_lbl = W.QLabel("No active plan loaded.")
        self.summary_lbl.setStyleSheet("color: #94A3B8; font-size: 10px;")
        lay.addWidget(self.summary_lbl)

        self.overall_bar = W.QProgressBar()
        self.overall_bar.setRange(0, 100)
        self.overall_bar.setValue(0)
        self.overall_bar.setFormat("Overall: %p%")
        lay.addWidget(self.overall_bar)

        t_lbl = W.QLabel("TASKS & EXECUTION STATUS")
        t_lbl.setStyleSheet("font-size: 9.5px; font-weight: 700; color: #94A3B8; letter-spacing: 0.5px;")
        lay.addWidget(t_lbl)

        self.tasks_tbl = W.QTableWidget(0, 6)
        self.tasks_tbl.setHorizontalHeaderLabels(["Task", "Role", "Endpoint / Worker", "Progress", "Tag (Tries)", "Explanation"])
        self.tasks_tbl.verticalHeader().setVisible(False)
        self.tasks_tbl.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.tasks_tbl.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        th = self.tasks_tbl.horizontalHeader()
        th.setSectionResizeMode(0, W.QHeaderView.ResizeToContents)
        th.setSectionResizeMode(1, W.QHeaderView.ResizeToContents)
        th.setSectionResizeMode(2, W.QHeaderView.ResizeToContents)
        th.setSectionResizeMode(3, W.QHeaderView.Fixed)
        self.tasks_tbl.setColumnWidth(3, 110)
        th.setSectionResizeMode(4, W.QHeaderView.ResizeToContents)
        th.setSectionResizeMode(5, W.QHeaderView.Stretch)
        lay.addWidget(self.tasks_tbl, 3)

        c_lbl = W.QLabel("ANALYSIS & VALIDATION CHECKS")
        c_lbl.setStyleSheet("font-size: 9.5px; font-weight: 700; color: #94A3B8; letter-spacing: 0.5px;")
        lay.addWidget(c_lbl)

        self.checks_tbl = W.QTableWidget(0, 4)
        self.checks_tbl.setHorizontalHeaderLabels(["Check", "Endpoint", "Validation Tag", "Evidence / Reason"])
        self.checks_tbl.verticalHeader().setVisible(False)
        self.checks_tbl.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        ch = self.checks_tbl.horizontalHeader()
        ch.setSectionResizeMode(0, W.QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(1, W.QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(2, W.QHeaderView.ResizeToContents)
        ch.setSectionResizeMode(3, W.QHeaderView.Stretch)
        lay.addWidget(self.checks_tbl, 2)

        self._timer = C.QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    def _discover_plans(self) -> list[str]:
        if self._explicit_plans is not None:
            return [p for p in self._explicit_plans if p]
        st = self.store.read()
        out: list[str] = []
        active = str(st.get("active_plan_path") or "").strip()
        if active:
            out.append(active)
        for p in st.get("tracked_plans") or []:
            if p and p not in out:
                out.append(str(p))
        return out

    def _on_session_changed(self, _idx: int) -> None:
        path = self.session_combo.currentData()
        if path:
            self._current_path = str(path)
            self._render_plan(load_json_safe(Path(self._current_path), {}))

    def refresh(self) -> None:
        plans = self._discover_plans()
        cur_data = [self.session_combo.itemData(i) for i in range(self.session_combo.count())]
        if plans != cur_data:
            self.session_combo.blockSignals(True)
            self.session_combo.clear()
            for p in plans:
                label = Path(p).parent.parent.name + " — " + Path(p).name
                self.session_combo.addItem(label, p)
            if self._current_path in plans:
                self.session_combo.setCurrentIndex(plans.index(self._current_path))
            elif plans:
                self._current_path = plans[0]
                self.session_combo.setCurrentIndex(0)
            self.session_combo.blockSignals(False)

        if not self._current_path:
            self.summary_lbl.setText("No active plan found yet. Run fleet-plan in OpenCode to start.")
            self.overall_bar.setValue(0)
            self.tasks_tbl.setRowCount(0)
            self.checks_tbl.setRowCount(0)
            return
        plan = load_json_safe(Path(self._current_path), {})
        self._render_plan(plan)

    def _render_plan(self, plan: dict[str, Any]) -> None:
        tasks = list(plan.get("tasks") or [])
        checks = list(plan.get("checklist") or [])
        if not plan:
            self.summary_lbl.setText(f"Plan file unreadable or empty: {self._current_path}")
            return

        passed_t = sum(1 for t in tasks if str(t.get("status")).lower() == "passed")
        verified_c = sum(1 for c in checks if str(c.get("status")).lower() == "passed")
        total_units = max(1, len(tasks) + len(checks))
        pct = int(round(100.0 * (passed_t + verified_c) / total_units))
        self.overall_bar.setValue(pct)
        self.overall_bar.setFormat(f"Overall: {pct}%  ({passed_t}/{len(tasks)} tasks · {verified_c}/{len(checks)} checks)")
        self.summary_lbl.setText(
            f"Project: {plan.get('title', 'Untitled')}  •  Planning model: {plan.get('master', '—')}  •  Status: {str(plan.get('status', 'planned')).upper()}"
        )

        self.tasks_tbl.setRowCount(len(tasks))
        for r, t in enumerate(tasks):
            st = str(t.get("status") or "pending").lower()
            worker = str(t.get("last_worker") or ", ".join(t.get("assigned_endpoints") or []) or "—")
            tag = format_task_tag(t).strip("`")
            expl = str(t.get("last_error") or ("Completed cleanly" if st == "passed" else "Waiting for assignment/execution"))

            self.tasks_tbl.setItem(r, 0, W.QTableWidgetItem(f"{t.get('id', '')} {t.get('title', '')}".strip()))
            self.tasks_tbl.setItem(r, 1, W.QTableWidgetItem(str(t.get("role") or "coding").upper()))
            self.tasks_tbl.setItem(r, 2, W.QTableWidgetItem(worker))

            bar = W.QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(_task_progress_value(st))
            col = _task_bar_color(st)
            bar.setStyleSheet(
                f"QProgressBar {{ background: #0E141B; border: 1px solid #223042; border-radius: 4px; text-align: center; font-size: 9px; min-height: 14px; }}"
                f"QProgressBar::chunk {{ background: {col}; border-radius: 3px; }}"
            )
            self.tasks_tbl.setCellWidget(r, 3, bar)

            tag_item = W.QTableWidgetItem(tag)
            if "CORRECTLY COMPLETED" in tag:
                tag_item.setForeground(G.QColor("#86EFAC"))
            elif "HAS BUGS" in tag:
                tag_item.setForeground(G.QColor("#FCA5A5"))
            elif "ONGOING" in tag or "RETRY" in tag or "BUG FIX" in tag:
                tag_item.setForeground(G.QColor("#7DD3FC"))
            self.tasks_tbl.setItem(r, 4, tag_item)
            self.tasks_tbl.setItem(r, 5, W.QTableWidgetItem(expl[:140]))
            self.tasks_tbl.setRowHeight(r, 28)

        self.checks_tbl.setRowCount(len(checks))
        for r, c in enumerate(checks):
            st = str(c.get("status") or "pending").lower()
            eps = ", ".join(c.get("assigned_endpoints") or []) or "—"
            tag = format_check_tag(c).strip("`")
            ev = str(c.get("evidence") or c.get("verify_cmd") or "—")

            self.checks_tbl.setItem(r, 0, W.QTableWidgetItem(f"{c.get('id', '')} {c.get('description', '')}".strip()))
            self.checks_tbl.setItem(r, 1, W.QTableWidgetItem(eps))
            ti = W.QTableWidgetItem(tag)
            if "VERIFIED" in tag:
                ti.setForeground(G.QColor("#86EFAC"))
            elif "VALIDATION FAILED" in tag:
                ti.setForeground(G.QColor("#FCA5A5"))
            self.checks_tbl.setItem(r, 2, ti)
            self.checks_tbl.setItem(r, 3, W.QTableWidgetItem(ev.replace("\n", " ")[:140]))
            self.checks_tbl.setRowHeight(r, 26)
