#!/usr/bin/env python3
"""Standalone popups for `fleet-assign` mode and explicit OpenCode mode switching.

  - `AssignChooserPopup`: Shown when entering `fleet-assign` (or after a batch
    completes) so the user chooses whether to assign **Tasks** (→ `fleet-execute`)
    or **Checklist** checks (→ `fleet-analyze`).
  - `ModeSwitchPopup`: Compact always-on-top reminder telling the user which
    OpenCode mode to Tab into next, with one-click trigger copy.
"""
from __future__ import annotations

from pathlib import Path
import sys

from PySide6 import QtCore as C, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.planner import PlanStore
from orchestrator.task_assign_popup import POPUP_STYLE


class AssignChooserPopup(W.QWidget):
    """Lets the user choose between assigning Tasks or Checklist checks."""

    chose_tasks = C.Signal()
    chose_checklist = C.Signal()

    def __init__(self, plan_path: str | Path, parent=None):
        super().__init__(parent)
        self.plan_path = Path(plan_path)
        self.store = PlanStore(self.plan_path.parent.parent)
        plan = self.store.load_plan()
        pending_t = self.store.pending_tasks()
        checks = list(plan.get("checklist") or [])
        open_c = [c for c in checks if str(c.get("status") or "pending").lower() != "passed"]
        failed_c = [c for c in checks if str(c.get("status") or "").lower() == "failed"]

        self.setWindowTitle("Fleet-Control — Assignment Mode")
        self.setWindowFlags(C.Qt.Window | C.Qt.WindowStaysOnTopHint)
        self.setFixedSize(460, 215)
        self.setStyleSheet(POPUP_STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        lay = W.QVBoxLayout(shell)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        title = W.QLabel(f"Assign Next Batch — {plan.get('title', 'Fleet Plan')}")
        title.setStyleSheet("font-size: 13px; font-weight: 700; color: #F8FAFC;")
        sub = W.QLabel(
            f"{len(pending_t)} pending task(s)  •  {len(open_c)} unverified check(s)"
            + (f"  •  {len(failed_c)} failed" if failed_c else "")
        )
        sub.setStyleSheet(f"font-size: 10px; color: {'#FCA5A5' if failed_c else '#94A3B8'};")
        hint = W.QLabel("Choose what to assign right now (you can run partial batches in any order):")
        hint.setStyleSheet("font-size: 10px; color: #CBD5E1;")
        lay.addWidget(title)
        lay.addWidget(sub)
        lay.addWidget(hint)

        btns = W.QHBoxLayout()
        btns.setSpacing(10)

        t_btn = W.QPushButton(f"Tasks ({len(pending_t)})\nAssign & Execute")
        t_btn.setMinimumHeight(54)
        t_btn.setStyleSheet(
            "QPushButton { background: #1E3A5F; border: 1.5px solid #38BDF8; color: #E0F2FE; border-radius: 8px; font-size: 11px; font-weight: 700; }"
            "QPushButton:hover { background: #1D4ED8; }"
        )
        t_btn.clicked.connect(self._pick_tasks)

        c_btn = W.QPushButton(f"Checklist ({len(open_c)})\nAssign & Verify")
        c_btn.setMinimumHeight(54)
        c_btn.setStyleSheet(
            "QPushButton { background: #3B0764; border: 1.5px solid #A78BFA; color: #F3E8FF; border-radius: 8px; font-size: 11px; font-weight: 700; }"
            "QPushButton:hover { background: #5B21B6; }"
        )
        c_btn.clicked.connect(self._pick_checks)

        btns.addWidget(t_btn, 1)
        btns.addWidget(c_btn, 1)
        lay.addLayout(btns)

        ftr = W.QHBoxLayout()
        ftr.addStretch(1)
        close_btn = W.QPushButton("Close")
        close_btn.clicked.connect(self.close)
        ftr.addWidget(close_btn)
        lay.addLayout(ftr)

    def _pick_tasks(self) -> None:
        self.chose_tasks.emit()
        self.close()

    def _pick_checks(self) -> None:
        self.chose_checklist.emit()
        self.close()


class ModeSwitchPopup(W.QWidget):
    """Compact modal reminding the user to Tab into the next OpenCode mode."""

    def __init__(self, target_mode: str, trigger_text: str, summary: str = "", parent=None):
        super().__init__(parent)
        self._trigger = trigger_text
        self.setWindowTitle(f"Switch Mode → {target_mode}")
        self.setWindowFlags(C.Qt.Window | C.Qt.WindowStaysOnTopHint)
        self.setFixedSize(420, 175)
        self.setStyleSheet(POPUP_STYLE)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        lay = W.QVBoxLayout(shell)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)

        title = W.QLabel(f"Switch OpenCode Mode → {target_mode}")
        title.setStyleSheet("font-size: 13px; font-weight: 700; color: #F8FAFC;")
        lay.addWidget(title)

        if summary:
            sl = W.QLabel(summary)
            sl.setWordWrap(True)
            sl.setStyleSheet("font-size: 10px; color: #94A3B8;")
            lay.addWidget(sl)

        step = W.QLabel(f'Press Tab in OpenCode → select "{target_mode}" and paste:  {trigger_text}')
        step.setWordWrap(True)
        step.setStyleSheet("font-size: 10.5px; color: #86EFAC; font-weight: 700;")
        lay.addWidget(step)

        ftr = W.QHBoxLayout()
        copy_btn = W.QPushButton("Copy Trigger")
        copy_btn.clicked.connect(self._copy)
        ok_btn = W.QPushButton("Got It")
        ok_btn.setObjectName("primary")
        ok_btn.clicked.connect(self.close)
        ftr.addStretch(1)
        ftr.addWidget(copy_btn)
        ftr.addWidget(ok_btn)
        lay.addLayout(ftr)

    def _copy(self) -> None:
        try:
            W.QApplication.clipboard().setText(self._trigger)
        except Exception:
            pass
