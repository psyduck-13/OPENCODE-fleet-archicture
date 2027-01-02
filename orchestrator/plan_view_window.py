#!/usr/bin/env python3
"""Standalone GUI view for the active `.fleet/plan.json` tasks, descriptions, and skills."""
from __future__ import annotations

from pathlib import Path
import sys

from PySide6 import QtCore as C, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.planner import ROLE_LABELS, compute_phase_gate_status, compute_task_waves
from orchestrator.state import FleetStateStore, load_json_safe
from orchestrator.task_assign_popup import ROLE_COLORS
from orchestrator.ui_theme import FramelessMixin, make_close_button


class PlanViewWindow(FramelessMixin, W.QWidget):
    """Displays tasks created in `fleet-plan` with short descriptions, role badges, and skills."""

    def __init__(self, store: FleetStateStore | None = None, plan_path: str | Path = "", parent=None):
        super().__init__(parent)
        self.store = store or FleetStateStore()
        self._explicit_plan = str(plan_path or "")

        self.setWindowTitle("Fleet-Control — Active Plan")
        self.init_frameless(on_top=True)
        self.resize(740, 480)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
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
        self.title_lbl.setObjectName("title")
        self.sub_lbl = W.QLabel("")
        self.sub_lbl.setObjectName("subtitle")
        tbox.addWidget(self.title_lbl)
        tbox.addWidget(self.sub_lbl)
        hdr.addLayout(tbox, 1)
        ref_btn = W.QPushButton("↻ Refresh")
        ref_btn.clicked.connect(self.refresh)
        hdr.addWidget(ref_btn)
        hdr.addWidget(make_close_button(self))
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

    @staticmethod
    def _clear_layout(lay: W.QLayout) -> None:
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            else:
                sub = item.layout()
                if sub is not None:
                    PlanViewWindow._clear_layout(sub)
                    sub.deleteLater()

    def refresh(self) -> None:
        self._clear_layout(self._list)

        p_str = self._explicit_plan or str(self.store.read().get("active_plan_path") or "").strip()
        if not p_str or not Path(p_str).is_file():
            self.title_lbl.setText("No Active Plan")
            self.sub_lbl.setText("Run fleet-plan in OpenCode to generate .fleet/plan.json.")
            return

        plan = load_json_safe(Path(p_str), {})
        tasks = list(plan.get("tasks") or [])
        phases = list(plan.get("phases") or [])
        gates = compute_phase_gate_status(plan)
        wave_info = compute_task_waves(tasks)
        unlocks_map = wave_info["unlocks"]
        max_w = wave_info["max_wave"]
        cx_tier = str(plan.get("complexity_tier") or "").upper()
        cx_score = plan.get("complexity_score")
        phase_txt = f"  •  {len(phases)} phase(s)" if phases else ""
        cx_txt = f"  •  {cx_tier} ({cx_score}/10)" if cx_tier and cx_score is not None else ""
        wave_txt = f"  •  {max_w} wave(s)" if max_w > 1 else ""
        self.title_lbl.setText(str(plan.get("title") or "Untitled Plan"))
        self.sub_lbl.setText(
            f"Planning model: {plan.get('master', '—')}  •  {len(tasks)} task(s){phase_txt}{wave_txt}{cx_txt}  •  Status: {str(plan.get('status', 'planned')).upper()}"
        )

        phase_by_id = {str(p.get("id") or ""): p for p in phases if p.get("id")}
        shown_phases: set[str] = set()

        for wave_num, wave_tasks in wave_info["grouped"]:
            if max_w > 1 or wave_info["cycles"]:
                is_cycle = bool(wave_info["cycles"] and wave_num > max_w)
                hdr_txt = (
                    "CIRCULAR DEPENDENCY — FIX PLAN"
                    if is_cycle
                    else (f"WAVE {wave_num} — READY NOW (PARALLEL)" if wave_num == 1 else f"WAVE {wave_num} — RUNS AFTER PREREQUISITES PASS")
                )
                w_lbl = W.QLabel(hdr_txt)
                w_lbl.setObjectName("section")
                w_lbl.setStyleSheet(
                    f"font-size: 9px; font-weight: 700; letter-spacing: 0.6px; padding: 4px 2px 1px 2px; "
                    f"color: {'#FCA5A5' if is_cycle else ('#86EFAC' if wave_num == 1 else '#FDE68A')}; background: transparent; border: 0;"
                )
                self._list.addWidget(w_lbl)

            for t in wave_tasks:
                tid = str(t.get("id") or "")
                pid = str(t.get("phase_id") or "")
                if pid and pid in phase_by_id and pid not in shown_phases and len(phases) > 1:
                    shown_phases.add(pid)
                    pobj = phase_by_id[pid]
                    gst = gates.get(pid, str(pobj.get("gate_status") or "pending")).upper()
                    gcol = {"VERIFIED": ("#14532D", "#86EFAC"), "FAILED": ("#7F1D1D", "#FCA5A5")}.get(gst, ("#78350F", "#FDE68A"))
                    ph_row = W.QHBoxLayout()
                    ph_row.setContentsMargins(0, 4, 0, 1)
                    ph_lbl = W.QLabel(f"PHASE {pid.lstrip('p').upper()} — {pobj.get('title', pid)}")
                    ph_lbl.setStyleSheet("font-size: 9.5px; font-weight: 700; color: #E2E8F0; background: transparent; border: 0;")
                    g_badge = W.QLabel(f"GATE: {gst}")
                    g_badge.setStyleSheet(f"background: {gcol[0]}; color: {gcol[1]}; border-radius: 4px; padding: 1px 6px; font-size: 8px; font-weight: 700;")
                    ph_row.addWidget(ph_lbl)
                    ph_row.addWidget(g_badge)
                    ph_row.addStretch(1)
                    self._list.addLayout(ph_row)
                role = str(t.get("role") or "coding").lower()
                rlabel = ROLE_LABELS.get(role, role.title()).upper()
                rbg, rfg = ROLE_COLORS.get(role, ("#1E293B", "#CBD5E1"))
                skills = ", ".join(t.get("skills_needed") or []) or "general"
                files = ", ".join(t.get("target_files") or []) or "—"
                desc = str(t.get("instruction") or "").strip().replace("\n", " ")[:180]
                deps = [str(d) for d in (t.get("depends_on") or []) if str(d)]
                unlocks = unlocks_map.get(tid, [])
                st = str(t.get("status") or "pending").lower()

                card = W.QFrame()
                card.setObjectName("taskRow")
                cl = W.QVBoxLayout(card)
                cl.setContentsMargins(10, 8, 10, 8)
                cl.setSpacing(3)

                top = W.QHBoxLayout()
                top.setSpacing(6)
                nl = W.QLabel(f"{tid}  {t.get('title', '')}".strip())
                nl.setStyleSheet("font-weight: 700; font-size: 11px; color: #F8FAFC;")
                badge = W.QLabel(rlabel)
                badge.setStyleSheet(
                    f"background: {rbg}; color: {rfg}; border-radius: 4px; padding: 1px 6px; font-size: 8.5px; font-weight: 700;"
                )
                top.addWidget(nl)
                top.addWidget(badge)
                if deps:
                    db = W.QLabel(f"← After: {', '.join(deps)}")
                    db.setStyleSheet("background: #78350F; color: #FDE68A; border-radius: 4px; padding: 1px 5px; font-size: 8px; font-weight: 700;")
                    top.addWidget(db)
                if unlocks:
                    ub = W.QLabel(f"→ Unlocks: {', '.join(unlocks)}")
                    ub.setStyleSheet("background: #0E4F6E; color: #7DD3FC; border-radius: 4px; padding: 1px 5px; font-size: 8px; font-weight: 700;")
                    top.addWidget(ub)
                top.addStretch(1)
                st_col = {"passed": "#86EFAC", "running": "#7DD3FC", "failed": "#FCA5A5"}.get(st, "#94A3B8")
                st_lbl = W.QLabel(st.upper())
                st_lbl.setStyleSheet(f"font-size: 8.5px; font-weight: 700; color: {st_col};")
                top.addWidget(st_lbl)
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
