"""Standalone floating LLM Status widget controller and entry point (`llm-status`)."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

from PySide6 import QtCore as C, QtGui as G, QtNetwork as N, QtWidgets as W

from .app import DEFAULTS, ROOT
from .backend import Backend
from .cloud_supervisor import SupervisorMode
from .core import Redactor, SharedState
from .registry import EndpointRegistry
from .status_widget import FloatingStatusWindow, STATUS_STYLE


class StatusController(C.QObject):
    """Dedicated lightweight controller for the standalone floating LLM Status widget."""

    def __init__(self, app: W.QApplication, config: dict, data_dir: Path, offline: bool = False):
        super().__init__()
        self.app = app
        self.config = config
        self.data_dir = Path(data_dir)
        self.stopping = False

        self.registry = EndpointRegistry(ROOT)
        self.state = SharedState(Redactor([e.credential for e in self.registry.endpoints.values()]))
        self.backend = Backend(self.registry, self.state, config, self.data_dir)
        self.routing_path = self.data_dir / "fleet-routing.json"
        self.enabled_slots = self._load_enabled_slots()

        self.window = FloatingStatusWindow(self, self.data_dir / "status-widget-layout.json")
        self.window.show()

        # System tray icon
        self.tray = W.QSystemTrayIcon(self)
        pixmap = G.QPixmap(32, 32)
        pixmap.fill(C.Qt.transparent)
        painter = G.QPainter(pixmap)
        painter.setRenderHint(G.QPainter.Antialiasing)
        painter.setBrush(G.QColor("#22B994"))
        painter.setPen(C.Qt.NoPen)
        painter.drawEllipse(4, 4, 24, 24)
        painter.end()
        self.tray.setIcon(G.QIcon(pixmap))
        self.tray.setToolTip("LLM Status Widget")

        menu = W.QMenu()
        menu.addAction("Show LLM Status", self.show_window)
        menu.addAction("Refresh All", self.window._refresh_all)
        menu.addSeparator()
        menu.addAction("Quit", self.shutdown)
        self.tray.setContextMenu(menu)
        self.tray_menu = menu
        self.tray.activated.connect(lambda *_: self.show_window())
        self.tray.show()

        self.timer = C.QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)

        if not offline:
            self.backend.start()
        self.refresh()

    def show_window(self):
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    def refresh(self):
        if not self.window.isVisible():
            return
        snapshot = self.state.snapshot(include_events=False, include_samples=True)
        self.window.refresh(snapshot)

    def _load_enabled_slots(self) -> dict[str, bool]:
        defaults = {"asus": True, "i7": True, "i9": True, "gpu2": True}
        try:
            if self.routing_path.is_file():
                saved = json.loads(self.routing_path.read_text()).get("enabled_slots") or {}
                for slot in defaults:
                    if slot in saved:
                        defaults[slot] = bool(saved[slot])
        except Exception:
            pass
        return defaults

    def is_slot_enabled(self, slot: str) -> bool:
        return bool(self.enabled_slots.get(slot, True))

    def set_slot_enabled(self, slot: str, enabled: bool):
        self.enabled_slots[slot] = bool(enabled)
        try:
            self.routing_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.routing_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"enabled_slots": self.enabled_slots}, indent=2) + "\n"
            )
            tmp.replace(self.routing_path)
        except Exception:
            pass
        self.refresh()

    def set_supervisor_mode(self, mode: SupervisorMode):
        opencode_path = self.registry.root / "opencode.json"
        if opencode_path.exists():
            try:
                cfg = json.loads(opencode_path.read_text())
                cfg["supervisor_mode"] = mode.value
                model = (
                    "openai/gpt-6.2-sol"
                    if mode == SupervisorMode.OPENAI_ONLY
                    else "nvidia/nvidia/nemotron-3-ultra-550b-a55b"
                )
                cfg["model"] = model
                for agent in ("architect", "supervisor", "reviewer"):
                    if agent in cfg.get("agents", {}):
                        cfg["agents"][agent]["model"] = model
                tmp = opencode_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(cfg, indent=2))
                tmp.replace(opencode_path)
            except Exception:
                pass
        self.backend.cloud_supervisor.set_mode(mode)
        self.refresh()

    def operation(
        self,
        key: str,
        action: str,
        model: Optional[str] = None,
        on_done: Optional[Callable[[bool, str], None]] = None,
    ) -> bool:
        confirmed = False
        force = False
        if action in ("stop", "restart", "unload", "load"):
            snap = self.state.snapshot(include_events=False, include_samples=False)
            ep = snap["endpoints"].get(key, {})
            is_busy = ep.get("active") is True or bool(snap.get("active", {}).get(key))
            if is_busy:
                confirmed = (
                    W.QMessageBox.question(
                        self.window,
                        "Active inference running",
                        f"{ep.get('name', key)} is currently generating. {action.title()} anyway and cancel the active request?",
                        W.QMessageBox.Yes | W.QMessageBox.No,
                        W.QMessageBox.No,
                    )
                    == W.QMessageBox.Yes
                )
                if not confirmed:
                    return False
                force = True
            elif ep.get("active") is None:
                confirmed = (
                    W.QMessageBox.question(
                        self.window,
                        "Activity unavailable",
                        "Cannot verify whether other clients are generating. Continue with this operation?",
                        W.QMessageBox.Yes | W.QMessageBox.No,
                        W.QMessageBox.No,
                    )
                    == W.QMessageBox.Yes
                )
                if not confirmed:
                    return False
        return self.backend.submit(key, action, model, confirmed, on_done=on_done, force=force)

    def shutdown(self):
        if self.stopping:
            return
        self.stopping = True
        self.timer.stop()
        self.window.save_layout()
        self.window.hide()
        self.tray.hide()
        thread = threading.Thread(target=self.backend.close, daemon=True)
        thread.start()
        self._exit_timer = C.QTimer(self)
        self._exit_timer.timeout.connect(lambda: self.app.quit() if not thread.is_alive() else None)
        self._exit_timer.start(100)


def main() -> int:
    parser = argparse.ArgumentParser(description="Standalone floating LLM Status widget")
    parser.add_argument("--config", type=Path, default=ROOT / "control-center.json")
    parser.add_argument("--data-dir", type=Path, default=ROOT / ".control-center")
    parser.add_argument("--offline", action="store_true", help="UI validation without network or SSH")
    parser.add_argument("--smoke-seconds", type=int)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--reset-layout", action="store_true", help="Reset floating window geometry")
    args = parser.parse_args()
    os.umask(0o077)

    config = dict(DEFAULTS)
    if args.config.exists():
        config.update(json.loads(args.config.read_text()))

    app = W.QApplication(sys.argv)
    app.setApplicationName("LLM Status")
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(STATUS_STYLE)

    args.data_dir.mkdir(parents=True, exist_ok=True)
    lock = C.QLockFile(str(args.data_dir / "status-widget.lock"))
    socket_name = str(args.data_dir.resolve() / "status-widget.sock")

    if not lock.tryLock(0):
        client = N.QLocalSocket()
        client.connectToServer(socket_name)
        if client.waitForConnected(1000):
            client.write(b"show")
            client.waitForBytesWritten(1000)
            client.disconnectFromServer()
            return 0
        print("LLM Status widget already running; desktop IPC unavailable.", file=sys.stderr)
        return 1

    N.QLocalServer.removeServer(socket_name)
    server = N.QLocalServer()
    server.setSocketOptions(N.QLocalServer.UserAccessOption)
    server.listen(socket_name)

    controller = StatusController(app, config, args.data_dir, offline=args.offline)
    if args.reset_layout:
        controller.window.fit_to_content()

    def show_existing():
        client = server.nextPendingConnection()
        controller.show_window()
        if client:
            client.disconnectFromServer()
            client.deleteLater()

    server.newConnection.connect(show_existing)

    # Graceful shutdown on SIGTERM / SIGINT (used by `stop-status` / systemd)
    signal.signal(signal.SIGTERM, lambda *_: controller.shutdown())
    signal.signal(signal.SIGINT, lambda *_: controller.shutdown())
    sig_pump = C.QTimer()
    sig_pump.start(250)
    sig_pump.timeout.connect(lambda: None)

    if args.screenshot:
        C.QTimer.singleShot(
            1800, lambda: controller.window.grab().save(str(args.screenshot))
        )
    if args.smoke_seconds:
        C.QTimer.singleShot(args.smoke_seconds * 1000, controller.shutdown)

    result = app.exec()
    server.close()
    lock.unlock()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
