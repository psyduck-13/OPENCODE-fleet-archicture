#!/usr/bin/env python3
"""Standalone Drag-and-Drop Check & Recovery Assignment Popup for `fleet-analyze`.

Reuses `DraggableEndpointChip`, `EndpointDropSlot`, and `collect_available_endpoints`
from `task_assign_popup.py`.

Features:
  - Every checklist item (`chk-*`) starts with an empty endpoint slot until the user
    assigns one or more endpoints (DeepSeek, Nemotron, OpenAI, Antigravity, or
    online/enabled ZeroTier nodes).
  - Supports selecting a subset of checks to verify first.
  - When a check FAILS, displays a per-row recovery selector:
      • Recheck      (re-verify using a different user-selected endpoint)
      • Fix Mistake  (targeted fix in `fleet-execute` via user-selected endpoint)
      • Redo Task    (reset linked task to `pending` so another endpoint/model redoes it)
"""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

from PySide6 import QtCore as C, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp_server.planner import PlanStore
from orchestrator.fleet_client import FleetClient, sync_agent_to_opencode
from orchestrator.task_assign_popup import (
    DraggableEndpointChip,
    EndpointDropSlot,
    collect_available_endpoints,
)
from orchestrator.ui_theme import FramelessMixin, make_close_button

STATUS_BADGE_COLORS = {
    "pending": ("#1E293B", "#CBD5E1"),
    "passed": ("#14532D", "#86EFAC"),
    "failed": ("#7F1D1D", "#FCA5A5"),
    "manual_review": ("#78350F", "#FDE68A"),
}


class AnalyzeAssignPopup(FramelessMixin, W.QWidget):
    """Standalone popup for assigning endpoints to checks & handling failed-check recovery."""

    action_dispatched = C.Signal(str, list)

    def __init__(
        self,
        plan_path: str | Path,
        client: FleetClient | None = None,
        endpoints: list[dict[str, str]] | None = None,
        auto_dispatch: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self.plan_path = Path(plan_path)
        self.ws_dir = self.plan_path.parent.parent
        self.store = PlanStore(self.ws_dir)
        self.client = client or FleetClient()
        self.auto_dispatch = auto_dispatch
        self.endpoints = endpoints if endpoints is not None else collect_available_endpoints(self.client)
        self._label_lookup = {e["id"]: (e["label"], e["kind"]) for e in self.endpoints}
        self._selected_ep = ""
        self._chips: list[DraggableEndpointChip] = []
        self._rows: list[tuple[dict[str, Any], W.QCheckBox, W.QComboBox, EndpointDropSlot]] = []

        self.setWindowTitle("Fleet-Control — Assign Checks & Recovery Endpoints")
        self.init_frameless(on_top=True)
        self.resize(800, 520)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        shell = W.QFrame()
        shell.setObjectName("shell")
        outer.addWidget(shell)

        lay = W.QVBoxLayout(shell)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        plan = self.store.load_plan()
        checks = list(plan.get("checklist") or [])
        failed_count = sum(1 for c in checks if c.get("status") == "failed")

        hdr = W.QHBoxLayout()
        tbox = W.QVBoxLayout()
        tbox.setSpacing(2)
        title_txt = (
            f"Check Recovery — {failed_count} Failed Check(s)"
            if failed_count
            else f"Assign Analysis Checks — {plan.get('title', 'Fleet Plan')}"
        )
        title = W.QLabel(title_txt)
        title.setObjectName("title")
        if failed_count:
            title.setStyleSheet("font-size: 13px; font-weight: 700; color: #FCA5A5;")
        sub = W.QLabel(
            "Drag (or click) endpoints into each check slot. For failed checks, pick Recheck, Fix Mistake, or Redo Task."
        )
        sub.setObjectName("subtitle")
        tbox.addWidget(title)
        tbox.addWidget(sub)
        hdr.addLayout(tbox, 1)
        hdr.addWidget(make_close_button(self), 0, C.Qt.AlignTop)
        lay.addLayout(hdr)

        # Endpoint Palette
        pal = W.QFrame()
        pal.setObjectName("section")
        pal_lay = W.QVBoxLayout(pal)
        pal_lay.setContentsMargins(10, 7, 10, 8)
        pal_lay.setSpacing(5)
        plbl = W.QLabel("AVAILABLE ONLINE & ENABLED ENDPOINTS (drag into check slots below)")
        plbl.setObjectName("section")
        pal_lay.addWidget(plbl)
        crow = W.QHBoxLayout()
        crow.setSpacing(6)
        for ep in self.endpoints:
            chip = DraggableEndpointChip(ep["id"], ep["label"], ep["kind"])
            chip.clicked.connect(self._on_select_chip)
            self._chips.append(chip)
            crow.addWidget(chip)
        crow.addStretch(1)
        pal_lay.addLayout(crow)
        lay.addWidget(pal)

        # Scrollable checklist rows
        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(W.QFrame.NoFrame)
        scroll.viewport().setStyleSheet("background: transparent;")
        host = W.QWidget()
        host.setStyleSheet("background: transparent;")
        hlay = W.QVBoxLayout(host)
        hlay.setContentsMargins(0, 0, 4, 0)
        hlay.setSpacing(7)

        for c in checks:
            cid = str(c.get("id") or "")
            st = str(c.get("status") or "pending").lower()
            sbg, sfg = STATUS_BADGE_COLORS.get(st, ("#1E293B", "#CBD5E1"))

            row = W.QFrame()
            row.setObjectName("taskRow")
            rl = W.QHBoxLayout(row)
            rl.setContentsMargins(10, 8, 10, 8)
            rl.setSpacing(10)

            cb = W.QCheckBox()
            cb.setChecked(st == "failed" or bool(c.get("assigned_endpoints")))
            cb.stateChanged.connect(self._refresh_footer)
            rl.addWidget(cb)

            info = W.QVBoxLayout()
            info.setSpacing(2)
            top = W.QHBoxLayout()
            top.setSpacing(6)
            nl = W.QLabel(f"{cid}  {c.get('description', cid)}")
            nl.setStyleSheet("font-weight: 700; font-size: 11px; color: #F8FAFC;")
            badge = W.QLabel(st.upper())
            badge.setStyleSheet(
                f"background: {sbg}; color: {sfg}; border-radius: 4px; padding: 1px 6px; font-size: 8.5px; font-weight: 700;"
            )
            top.addWidget(nl)
            top.addWidget(badge)
            top.addStretch(1)
            info.addLayout(top)

            if c.get("evidence") and st == "failed":
                ev = W.QLabel(str(c["evidence"]).splitlines()[-1][:90])
                ev.setStyleSheet("font-size: 9px; color: #FCA5A5;")
                info.addWidget(ev)
            elif c.get("verify_cmd"):
                cmd_l = W.QLabel(str(c["verify_cmd"])[:85])
                cmd_l.setStyleSheet("font-size: 9px; color: #94A3B8;")
                info.addWidget(cmd_l)
            rl.addLayout(info, 2)

            action_cb = W.QComboBox()
            action_cb.addItems(["Recheck", "Fix Mistake", "Redo Task"])
            cur_act = str(c.get("recovery_action") or "recheck").lower()
            action_cb.setCurrentIndex({"recheck": 0, "fix": 1, "redo": 2}.get(cur_act, 0))
            action_cb.setFixedWidth(104)
            action_cb.setStyleSheet(
                "QComboBox { background: #0E141B; border: 1px solid #334155; border-radius: 5px; padding: 3px 6px; color: #F8FAFC; font-size: 10px; }"
            )
            action_cb.setVisible(st == "failed")
            rl.addWidget(action_cb)

            slot = EndpointDropSlot(self._label_lookup)
            existing = list(c.get("assigned_endpoints") or [])
            if existing:
                slot.set_endpoints(existing)
            slot.changed.connect(lambda _cb=cb, _s=slot: self._on_slot_changed(_cb, _s))
            slot.clicked_empty.connect(self._on_slot_clicked)
            rl.addWidget(slot, 2)

            self._rows.append((c, cb, action_cb, slot))
            hlay.addWidget(row)

        hlay.addStretch(1)
        scroll.setWidget(host)
        lay.addWidget(scroll, 1)

        self.status_lbl = W.QLabel("")
        self.status_lbl.setStyleSheet("color: #93C5FD; font-size: 10px;")
        lay.addWidget(self.status_lbl)

        ftr = W.QHBoxLayout()
        ftr.setSpacing(8)
        save_btn = W.QPushButton("Save Assignments")
        save_btn.clicked.connect(self._save_only)
        self.apply_btn = W.QPushButton("Run Selected Checks (0)")
        self.apply_btn.setObjectName("primary")
        self.apply_btn.clicked.connect(self._run_selected)
        ftr.addStretch(1)
        ftr.addWidget(save_btn)
        ftr.addWidget(self.apply_btn)
        lay.addLayout(ftr)
        self._refresh_footer()

    def _on_select_chip(self, ep_id: str, _label: str, _kind: str) -> None:
        self._selected_ep = "" if self._selected_ep == ep_id else ep_id
        for chip in self._chips:
            chip.set_selected(chip.ep_id == self._selected_ep)
        self.status_lbl.setText(
            f"Selected '{self._selected_ep}' — click any check slot to assign." if self._selected_ep else ""
        )

    def _on_slot_clicked(self, slot: EndpointDropSlot) -> None:
        if self._selected_ep:
            slot.add_endpoint(self._selected_ep)

    def _on_slot_changed(self, cb: W.QCheckBox, slot: EndpointDropSlot) -> None:
        if slot.assigned and not cb.isChecked():
            cb.setChecked(True)
        self._refresh_footer()

    def _collect(self) -> tuple[dict[str, list[str]], dict[str, str], list[str]]:
        asgn: dict[str, list[str]] = {}
        acts: dict[str, str] = {}
        sel: list[str] = []
        act_map = {0: "recheck", 1: "fix", 2: "redo"}
        for c, cb, acb, slot in self._rows:
            cid = str(c.get("id") or "")
            asgn[cid] = list(slot.assigned)
            acts[cid] = act_map.get(acb.currentIndex(), "recheck")
            if cb.isChecked():
                sel.append(cid)
        return asgn, acts, sel

    def _refresh_footer(self) -> None:
        asgn, acts, sel = self._collect()
        ready = sum(1 for cid in sel if asgn.get(cid))
        has_fix_redo = any(acts.get(cid) in ("fix", "redo") for cid in sel if asgn.get(cid))
        label = f"Apply Fix/Redo & Run ({ready})" if has_fix_redo else f"Run Selected Checks ({ready})"
        self.apply_btn.setText(label)
        self.apply_btn.setEnabled(ready > 0)

    def _save_only(self) -> None:
        asgn, acts, sel = self._collect()
        self.store.save_checklist_assignments(asgn, selected_check_ids=sel, recovery_actions=acts)
        self.status_lbl.setText(f"Saved check assignments to {self.plan_path}")

    def _run_selected(self) -> None:
        asgn, acts, sel = self._collect()
        missing = [cid for cid in sel if not asgn.get(cid)]
        if missing:
            self.status_lbl.setText(f"Assign at least one endpoint to: {', '.join(missing)}")
            return
        if not sel:
            self.status_lbl.setText("Check at least one item.")
            return
        self.store.save_checklist_assignments(asgn, selected_check_ids=sel, recovery_actions=acts)

        # If any failed check chose Redo Task, reset linked task(s) with the newly selected endpoint(s)
        redo_tasks: list[str] = []
        for c, _cb, _acb, slot in self._rows:
            cid = str(c.get("id") or "")
            if cid in sel and acts.get(cid) == "redo":
                tid = str(c.get("task_id") or "").strip()
                if tid:
                    self.store.reset_task_for_redo(tid, new_endpoints=list(slot.assigned))
                    redo_tasks.append(tid)

        has_fix_or_redo = any(acts.get(cid) in ("fix", "redo") for cid in sel)
        if has_fix_or_redo:
            self.client.store.update(active_mode="execute", next_mode_hint="")
            sync_agent_to_opencode("fleet-execute")
            trig = "fix or redo the failed checks in .fleet/plan.json"
            mode_out = "execute"
        else:
            self.client.store.update(active_mode="analyze", next_mode_hint="")
            sync_agent_to_opencode("fleet-analyze")
            trig = "verify"
            mode_out = "analyze"
        try:
            W.QApplication.clipboard().setText(trig)
        except Exception:
            pass
        if self.auto_dispatch:
            import threading
            from mcp_server.executor import FleetExecutor
            from mcp_server.server import handle_tool_call

            ws_str = str(self.ws_dir)
            cli = self.client
            sel_checks = list(sel)
            redo_copy = list(redo_tasks)

            def _bg_analyze() -> None:
                try:
                    ex = FleetExecutor(cli)
                    if mode_out == "execute" and redo_copy:
                        handle_tool_call("fleet_execute_batch", {"workspace_dir": ws_str, "task_ids": redo_copy, "max_retries": 2}, cli, ex)
                    else:
                        handle_tool_call("fleet_verify_checklist", {"workspace_dir": ws_str, "check_ids": sel_checks}, cli, ex)
                except Exception:
                    pass

            threading.Thread(target=_bg_analyze, daemon=True).start()
        self.action_dispatched.emit(mode_out, redo_tasks or sel)
        self.close()
