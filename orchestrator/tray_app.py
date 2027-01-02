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

# On Wayland (GNOME Mutter), native Qt ignores window.move(x, y), breaking paired
# Graph + Inspection grouping. Prefer XWayland (xcb) when DISPLAY is available
# unless the caller explicitly set QT_QPA_PLATFORM (e.g. offscreen tests).
if sys.platform.startswith("linux") and os.environ.get("DISPLAY") and "QT_QPA_PLATFORM" not in os.environ:
    os.environ["QT_QPA_PLATFORM"] = "xcb"

from PySide6 import QtCore as C, QtWidgets as W

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from node.node_graph_window import NodeGraphWindow
from node.node_widget import NodeWidget
from orchestrator.orch_graph_window import OrchGraphWindow
from orchestrator.orch_inspect_window import OrchInspectWindow
from orchestrator.pipeline_board import PipelineBoardWindow
from orchestrator.plan_view_window import PlanViewWindow

IPC_SOCK_PATH = Path.home() / ".cache" / "fleet-control.sock"


def detect_installed_mode() -> str:
    sd = Path.home() / ".config" / "systemd" / "user"
    has_node = (sd / "fleet-node-agent.service").is_file() or (Path.home() / ".local/bin/node-setup").is_file()
    has_orch = (sd / "fleet-orchestrator-widget.service").is_file() or (Path.home() / ".local/bin/fleet-ui").is_file()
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
            try:
                os.chmod(IPC_SOCK_PATH, 0o600)
            except OSError:
                pass
            srv.listen(8)
            while True:
                conn, _ = srv.accept()
                try:
                    conn.settimeout(2.0)
                    data = conn.recv(256).decode("utf-8", "replace").strip()
                    if data:
                        for line in data.splitlines():
                            if line.strip():
                                bridge.command.emit(line.strip())
                except OSError:
                    pass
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

    plan_win: PlanViewWindow | None = None
    status_win: PipelineBoardWindow | None = None
    last_board_key: str = ""

    def _clear_stale_hint() -> None:
        if orch_inspect is None:
            return
        try:
            st = orch_inspect.client.store.read()
            hint = str(st.get("next_mode_hint") or "").lower()
            if hint in ("assign-chooser", "assign", "analyze-assign"):
                orch_inspect.client.store.update(next_mode_hint="")
        except Exception:
            pass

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
        _clear_stale_hint()
        if status_win is None:
            status_win = PipelineBoardWindow(store=orch_inspect.client.store, client=orch_inspect.client)
        else:
            status_win.refresh(force=True)
        status_win.show()
        status_win.raise_()
        status_win.activateWindow()

    if orch_inspect is not None:
        orch_inspect._open_pipeline_board_cb = _open_status_win

    def _poll_assign_hint() -> None:
        nonlocal last_board_key
        if orch_inspect is None:
            return
        try:
            st = orch_inspect.client.store.read()
            hint = str(st.get("next_mode_hint") or "").lower()
            if hint in ("assign-chooser", "assign", "analyze-assign"):
                plan_path_str = str(st.get("active_plan_path") or "").strip()
                if not plan_path_str or not Path(plan_path_str).is_file():
                    _clear_stale_hint()
                    return
                key = f"{plan_path_str}:{st.get('updated_at', 0)}"
                if key == last_board_key:
                    _clear_stale_hint()
                    return
                last_board_key = key
                _open_status_win()
        except Exception:
            pass

    if orch_inspect is not None:
        assign_timer = C.QTimer()
        assign_timer.setInterval(2500)
        assign_timer.timeout.connect(_poll_assign_hint)
        assign_timer.start()

    def _handle_ipc(cmd: str) -> None:
        if cmd in ("open_config", "toggle_orch_inspect"):
            _toggle_orch_inspect(orch_inspect)
        elif cmd == "open_plan":
            _open_plan_win()
        elif cmd in ("open_pipeline_board", "open_assignment", "open_status", "open_assign_popup", "open_analyze_popup"):
            _open_status_win()
        elif cmd in ("open_graph", "toggle_orch_graph", "toggle_orch"):
            _toggle_graph(orch_graph, slot=0, side="right")
            if orch_inspect is not None:
                orch_inspect._sync_timers()
        elif cmd in ("toggle_node_graph", "toggle_node"):
            _toggle_graph(node_graph, slot=0, side="left")
        elif cmd == "toggle_node_inspect":
            _toggle_node_inspect(node_inspect)
        elif cmd == "show_both":
            _toggle_graph(orch_graph, slot=0, side="right") if (orch_graph and not orch_graph.isVisible()) else None
            _toggle_graph(node_graph, slot=0, side="left") if (node_graph and not node_graph.isVisible()) else None
            if orch_inspect is not None:
                orch_inspect._sync_timers()
        elif cmd == "hide_all":
            for w in (orch_graph, orch_inspect, node_graph, node_inspect, status_win, plan_win):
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
            try:
                IPC_SOCK_PATH.unlink(missing_ok=True)
            except OSError:
                pass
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
