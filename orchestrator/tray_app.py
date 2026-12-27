#!/usr/bin/env python3
"""Fleet-Control UI v3 — Split Graph + Inspection launcher.

Everything starts HIDDEN until opened from the GNOME top-bar `● Fleet-Control`
menu (or fallback `--pill` button when running without the GNOME extension):
  - Orchestrator -> Graph View (compact detachable Always-on-Top strip)
                 -> Inspection & Setup (normal resizable window with circular gauges)
  - Worker Node  -> Graph View (compact detachable Always-on-Top strip)
                 -> Inspection & Setup (normal window with gauges & TempBar)
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import socket
import sys
import threading

from PySide6 import QtCore as C, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from node.node_graph_window import NodeGraphWindow
from node.node_widget import NodeWidget
from orchestrator.analyze_assign_popup import AnalyzeAssignPopup
from orchestrator.assign_chooser_popup import AssignChooserPopup, ModeSwitchPopup
from orchestrator.current_status_window import CurrentStatusWindow
from orchestrator.orch_graph_window import OrchGraphWindow
from orchestrator.orch_inspect_window import OrchInspectWindow
from orchestrator.plan_view_window import PlanViewWindow
from orchestrator.task_assign_popup import TaskAssignPopup

IPC_SOCK_PATH = Path.home() / ".cache" / "fleet-control.sock"


def detect_installed_mode() -> str:
    mode_file = Path.home() / ".config" / "fleet-v2" / "install_mode.txt"
    if mode_file.is_file():
        val = mode_file.read_text(encoding="utf-8").strip().lower()
        if val in ("node", "orchestrator", "both"):
            return val
    sd = Path.home() / ".config" / "systemd" / "user"
    lbin = Path.home() / ".local" / "bin"
    has_node = (
        (sd / "fleet-node-agent.service").is_file()
        or (lbin / "node-setup").is_file()
        or (lbin / "node-setup.cmd").is_file()
    )
    has_orch = (
        (sd / "fleet-orchestrator-widget.service").is_file()
        or (lbin / "fleet-ui").is_file()
        or (lbin / "fleet-ui.cmd").is_file()
    )
    if has_node and has_orch:
        return "both"
    if has_orch:
        return "orchestrator"
    return "node"


def _screen_geo() -> C.QRect:
    screen = W.QApplication.primaryScreen()
    return screen.availableGeometry() if screen else C.QRect(0, 0, 1920, 1080)


def _toggle_orch_inspect(w: OrchInspectWindow | None) -> None:
    if w is None:
        return
    if w.isVisible():
        w.slide_up()
    else:
        w.slide_down()


def _toggle_node_inspect(w: NodeWidget | None) -> None:
    if w is None:
        return
    if w.isVisible():
        w.slide_up()
    else:
        geo = _screen_geo()
        if w.graph_win is not None and w.graph_win.isVisible():
            w.move(w.graph_win.x(), w.graph_win.y() + w.graph_win.height() - 2)
        else:
            w.move(geo.left() + 14, geo.top() + 12)
        w.slide_down()


def _toggle_normal(w: W.QWidget | None) -> None:
    if w is None:
        return
    if w.isVisible():
        w.hide()
    else:
        w.showNormal()
        w.raise_()
        w.activateWindow()


def _toggle_graph(w: W.QWidget | None, slot: int = 0, side: str = "right") -> None:
    if w is None:
        return
    if w.isVisible():
        w.hide()
        return
    geo = _screen_geo()
    x = (geo.left() + 14) if side == "left" else (geo.right() - w.width() - 14)
    y = geo.top() + 12 + slot * 260
    w.move(max(geo.left() + 8, x), max(geo.top() + 8, y))
    w.showNormal()
    w.raise_()
    w.activateWindow()


class _IpcBridge(C.QObject):
    command = C.Signal(str)


def _start_ipc_server(bridge: _IpcBridge) -> None:
    def _serve() -> None:
        IPC_SOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            IPC_SOCK_PATH.unlink(missing_ok=True)
        except Exception:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(IPC_SOCK_PATH))
            srv.listen(8)
            while True:
                conn, _ = srv.accept()
                try:
                    data = conn.recv(256).decode("utf-8", "replace").strip()
                    if data:
                        for line in data.splitlines():
                            if line.strip():
                                bridge.command.emit(line.strip())
                finally:
                    conn.close()
        except Exception:
            pass
        finally:
            try:
                srv.close()
            except Exception:
                pass

    threading.Thread(target=_serve, daemon=True).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="Fleet-Control UI v3 Launcher")
    parser.add_argument("--mode", choices=("auto", "node", "orchestrator", "both"), default="auto")
    parser.add_argument("--agent-url", default=os.environ.get("FLEET_AGENT_URL", "http://127.0.0.1:9100"))
    parser.add_argument("--no-pill", action="store_true", help="Run headless IPC backend for GNOME top-bar extension")
    parser.add_argument("--show-graph", action="store_true", help="Open Graph View immediately on launch")
    args = parser.parse_args()

    mode = detect_installed_mode() if args.mode == "auto" else args.mode
    app = W.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    orch_graph: OrchGraphWindow | None = None
    orch_inspect: OrchInspectWindow | None = None
    node_graph: NodeGraphWindow | None = None
    node_inspect: NodeWidget | None = None

    if mode in ("orchestrator", "both"):
        orch_inspect = OrchInspectWindow(graph_window=None)
        orch_graph = OrchGraphWindow(
            on_inspect=lambda: _toggle_orch_inspect(orch_inspect)
        )
        orch_graph.attached_child = orch_inspect
        orch_inspect.graph_win = orch_graph
        orch_inspect._node_probe_visual.connect(orch_graph.set_node_probe_state)
        orch_inspect._master_probe_visual.connect(orch_graph.set_master_probe_state)

    if mode in ("node", "both"):
        node_inspect = NodeWidget(agent_url=args.agent_url, show_tray=False)
        node_inspect.setWindowFlags(C.Qt.FramelessWindowHint | C.Qt.Window)
        node_inspect.setAttribute(C.Qt.WA_TranslucentBackground, True)
        node_inspect.setWindowTitle("Fleet-Control — Node Inspection & Setup")
        node_inspect.pin_btn.hide()
        node_inspect.graph_btn.hide()
        # Move the existing live OrchestratorLinksGraph into the detachable NodeGraphWindow
        node_graph = NodeGraphWindow(
            node_inspect.orch_graph,
            on_inspect=lambda: _toggle_node_inspect(node_inspect),
        )
        node_graph.attached_child = node_inspect
        node_inspect.graph_win = node_graph

    assign_popup: TaskAssignPopup | None = None
    analyze_popup: AnalyzeAssignPopup | None = None
    chooser_popup: AssignChooserPopup | None = None
    switch_popup: ModeSwitchPopup | None = None
    plan_win: PlanViewWindow | None = None
    status_win: CurrentStatusWindow | None = None
    last_prompted_key: str = ""
    last_analyze_key: str = ""
    last_chooser_key: str = ""

    def _show_mode_switch(target_mode: str, trigger: str, summary: str = "") -> None:
        nonlocal switch_popup
        switch_popup = ModeSwitchPopup(target_mode, trigger, summary)
        switch_popup.show()
        switch_popup.raise_()
        switch_popup.activateWindow()

    def _open_assign_popup(force: bool = False) -> None:
        nonlocal assign_popup, last_prompted_key
        if orch_inspect is None:
            return
        st = orch_inspect.client.store.read()
        plan_path_str = str(st.get("active_plan_path") or "").strip()
        if not plan_path_str or not Path(plan_path_str).is_file():
            return
        key = f"{plan_path_str}:{st.get('updated_at', 0)}"
        if not force and key == last_prompted_key:
            return
        if assign_popup is not None and assign_popup.isVisible():
            assign_popup.raise_()
            assign_popup.activateWindow()
            return
        last_prompted_key = key
        assign_popup = TaskAssignPopup(plan_path_str, client=orch_inspect.client)
        assign_popup.execution_ready.connect(
            lambda ids: _show_mode_switch(
                "fleet-execute",
                "go",
                f"{len(ids)} task(s) assigned and ready to execute.",
            )
        )
        assign_popup.show()
        assign_popup.raise_()
        assign_popup.activateWindow()

    def _open_analyze_popup(force: bool = False) -> None:
        nonlocal analyze_popup, last_analyze_key
        if orch_inspect is None:
            return
        st = orch_inspect.client.store.read()
        plan_path_str = str(st.get("active_plan_path") or "").strip()
        if not plan_path_str or not Path(plan_path_str).is_file():
            return
        key = f"{plan_path_str}:{st.get('updated_at', 0)}"
        if not force and key == last_analyze_key:
            return
        if analyze_popup is not None and analyze_popup.isVisible():
            analyze_popup.raise_()
            analyze_popup.activateWindow()
            return
        last_analyze_key = key
        analyze_popup = AnalyzeAssignPopup(plan_path_str, client=orch_inspect.client)
        analyze_popup.action_dispatched.connect(
            lambda mode_out, ids: _show_mode_switch(
                "fleet-execute" if mode_out == "execute" else "fleet-analyze",
                "fix or redo the failed checks in .fleet/plan.json" if mode_out == "execute" else "verify",
                f"{len(ids)} item(s) queued.",
            )
        )
        analyze_popup.show()
        analyze_popup.raise_()
        analyze_popup.activateWindow()

    def _open_chooser_popup(force: bool = False) -> None:
        nonlocal chooser_popup, last_chooser_key
        if orch_inspect is None:
            return
        st = orch_inspect.client.store.read()
        plan_path_str = str(st.get("active_plan_path") or "").strip()
        if not plan_path_str or not Path(plan_path_str).is_file():
            return
        key = f"{plan_path_str}:{st.get('updated_at', 0)}"
        if not force and key == last_chooser_key:
            return
        if chooser_popup is not None and chooser_popup.isVisible():
            chooser_popup.raise_()
            chooser_popup.activateWindow()
            return
        last_chooser_key = key
        chooser_popup = AssignChooserPopup(plan_path_str)
        chooser_popup.chose_tasks.connect(lambda: _open_assign_popup(force=True))
        chooser_popup.chose_checklist.connect(lambda: _open_analyze_popup(force=True))
        chooser_popup.show()
        chooser_popup.raise_()
        chooser_popup.activateWindow()

    def _poll_assign_hint() -> None:
        if orch_inspect is None:
            return
        try:
            st = orch_inspect.client.store.read()
            hint = str(st.get("next_mode_hint") or "").lower()
            if hint == "assign-chooser":
                _open_chooser_popup(force=False)
            elif hint == "assign":
                _open_assign_popup(force=False)
            elif hint == "analyze-assign":
                _open_analyze_popup(force=False)
        except Exception:
            pass

    if orch_inspect is not None:
        assign_timer = C.QTimer()
        assign_timer.setInterval(2500)
        assign_timer.timeout.connect(_poll_assign_hint)
        assign_timer.start()

    def _open_plan_win() -> None:
        nonlocal plan_win
        if orch_inspect is None:
            return
        if plan_win is None:
            plan_win = PlanViewWindow(store=orch_inspect.client.store)
        plan_win.refresh()
        plan_win.show()
        plan_win.raise_()
        plan_win.activateWindow()

    def _open_status_win() -> None:
        nonlocal status_win
        if orch_inspect is None:
            return
        if status_win is None:
            status_win = CurrentStatusWindow(store=orch_inspect.client.store)
        status_win.refresh()
        status_win.show()
        status_win.raise_()
        status_win.activateWindow()

    def _handle_ipc(cmd: str) -> None:
        if cmd in ("open_config", "toggle_orch_inspect"):
            _toggle_orch_inspect(orch_inspect)
        elif cmd == "open_plan":
            _open_plan_win()
        elif cmd in ("open_assignment", "open_assign_popup"):
            _open_chooser_popup(force=True)
        elif cmd in ("open_graph", "toggle_orch_graph", "toggle_orch"):
            _toggle_graph(orch_graph, slot=0, side="right")
        elif cmd == "open_status":
            _open_status_win()
        elif cmd == "open_analyze_popup":
            _open_analyze_popup(force=True)
        elif cmd in ("toggle_node_graph", "toggle_node"):
            _toggle_graph(node_graph, slot=0, side="left")
        elif cmd == "toggle_node_inspect":
            _toggle_node_inspect(node_inspect)
        elif cmd == "show_both":
            _toggle_graph(orch_graph, slot=0, side="right") if (orch_graph and not orch_graph.isVisible()) else None
            _toggle_graph(node_graph, slot=0, side="left") if (node_graph and not node_graph.isVisible()) else None
        elif cmd == "hide_all":
            for w in (orch_graph, orch_inspect, node_graph, node_inspect):
                if w is not None:
                    w.hide()
        elif cmd == "refresh_all":
            if orch_inspect is not None:
                orch_inspect.on_refresh_master()
            if node_inspect is not None:
                node_inspect._on_refresh()
        elif cmd == "stop_run":
            if orch_inspect is not None:
                orch_inspect.on_abort_workflow()
        elif cmd == "quit":
            app.quit()

    ipc = _IpcBridge()
    ipc.command.connect(_handle_ipc)
    _start_ipc_server(ipc)

    # Everything starts HIDDEN unless explicitly asked via --show-graph or a first-click pending command
    if args.show_graph:
        _toggle_graph(orch_graph or node_graph, slot=0)
    pending_path = Path.home() / ".cache" / "fleet-control.pending"
    if pending_path.is_file():
        try:
            pending_cmds = pending_path.read_text(encoding="utf-8").splitlines()
            pending_path.unlink(missing_ok=True)
            for pcmd in pending_cmds:
                if pcmd.strip():
                    C.QTimer.singleShot(120, lambda c=pcmd.strip(): _handle_ipc(c))
        except Exception:
            pass

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
