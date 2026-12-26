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
from orchestrator.orch_graph_window import OrchGraphWindow
from orchestrator.orch_inspect_window import OrchInspectWindow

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


def _toggle_graph(w: W.QWidget | None, slot: int = 0) -> None:
    if w is None:
        return
    if w.isVisible():
        w.hide()
        return
    geo = _screen_geo()
    x = geo.right() - w.width() - 14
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

    def _handle_ipc(cmd: str) -> None:
        if cmd in ("toggle_orch_graph", "toggle_orch"):
            _toggle_graph(orch_graph, slot=0)
        elif cmd == "toggle_orch_inspect":
            _toggle_orch_inspect(orch_inspect)
        elif cmd in ("toggle_node_graph", "toggle_node"):
            _toggle_graph(node_graph, slot=1 if (orch_graph and orch_graph.isVisible()) else 0)
        elif cmd == "toggle_node_inspect":
            _toggle_node_inspect(node_inspect)
        elif cmd == "show_both":
            _toggle_graph(orch_graph, slot=0) if (orch_graph and not orch_graph.isVisible()) else None
            _toggle_graph(node_graph, slot=1) if (node_graph and not node_graph.isVisible()) else None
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

    # Everything starts HIDDEN unless explicitly asked via --show-graph
    if args.show_graph:
        _toggle_graph(orch_graph or node_graph, slot=0)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
