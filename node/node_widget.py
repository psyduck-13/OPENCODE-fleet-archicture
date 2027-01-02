#!/usr/bin/env python3
"""Compact, elegant PySide6 floating widget for each Ollama worker node device.

Features:
  - Standardized status badge:
      NotAvailable | NotEnabled | ON-(invoked) | ON-(idle) | ON-(running)
  - Circular speedometer gauges for CPU, GPU, and RAM
  - Vertical red thermometer bar for peak CPU/GPU temperature (°C)
  - Orchestrator toggle button with live engagement tag (replaces checkbox)
  - Compact Active User strip showing ONLY which system name + IP is using the node
  - Strictly separated controls: Refresh (↻), Start, Stop, Model dropdown, Load, Unload
  - Launch Terminal button (unlocked when orchestrator control is disabled)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

DEFAULT_AGENT_URL = "http://127.0.0.1:9100"

NODE_STYLE = """
QWidget { color: #E2E8F0; font-family: Ubuntu Sans, Sans-Serif; font-size: 11.5px; }
QFrame#surface { background: #0E141B; border: 1px solid #223042; border-radius: 14px; }
QFrame#card { background: #151F2B; border: 1px solid #243345; border-radius: 10px; }
QFrame#userStrip { background: #121A24; border: 1px solid #1E2D3D; border-radius: 8px; }
QLabel { background: transparent; border: 0; }
QLabel#title { font-size: 13px; font-weight: 700; color: #F8FAFC; }
QLabel#muted { color: #94A3B8; font-size: 10px; }
QComboBox { background: #0F172A; border: 1px solid #334155; border-radius: 6px; padding: 5px 8px; font-size: 11.5px; color: #F1F5F9; min-height: 22px; }
QComboBox:hover { border-color: #60A5FA; }
QComboBox::drop-down { border: 0; width: 20px; }
QComboBox QAbstractItemView { background-color: rgba(15, 23, 42, 232); border: 1px solid #475569; border-radius: 6px; padding: 4px; color: #F8FAFC; font-size: 12px; outline: 0; selection-background-color: #2563EB; selection-color: #FFFFFF; }
QComboBox QAbstractItemView::item { padding: 6px 10px; min-height: 24px; color: #F8FAFC; background: transparent; border-radius: 4px; }
QComboBox QAbstractItemView::item:hover { background-color: rgba(59, 130, 246, 150); color: #FFFFFF; }
QComboBox QAbstractItemView::item:selected { background-color: #2563EB; color: #FFFFFF; }
QPushButton { background: #1E293B; border: 1px solid #334155; border-radius: 6px; padding: 4px 8px; font-size: 11px; font-weight: 600; color: #E2E8F0; }
QPushButton:hover { background: #273549; border-color: #475569; }
QPushButton:disabled { background: #111827; color: #475569; border-color: #1E293B; }
QPushButton#startBtn { background: #14532D; border-color: #16A34A; color: #DCFCE7; }
QPushButton#startBtn:hover { background: #166534; }
QPushButton#stopBtn { background: #7F1D1D; border-color: #DC2626; color: #FEE2E2; }
QPushButton#stopBtn:hover { background: #991B1B; }
QPushButton#loadBtn { background: #312E81; border-color: #6366F1; color: #E0E7FF; padding: 3px 7px; font-size: 10.5px; }
QPushButton#loadBtn:hover { background: #3730A3; border-color: #818CF8; color: #FFFFFF; }
QPushButton#loadBtn:pressed { background: #1E1B4B; }
QPushButton#loadBtn:disabled { background: #111827; border-color: #1E293B; color: #475569; }
QPushButton#unloadBtn { background: #78350F; border-color: #D97706; color: #FEF3C7; padding: 3px 7px; font-size: 10.5px; }
QPushButton#unloadBtn:hover { background: #92400E; border-color: #F59E0B; color: #FFFFFF; }
QPushButton#unloadBtn:pressed { background: #451A03; }
QPushButton#unloadBtn:disabled { background: #111827; border-color: #1E293B; color: #475569; }
QPushButton#termBtn { background: #1E3A5F; border-color: #3B82F6; color: #DBEAFE; }
QPushButton#termBtn:hover { background: #1D4ED8; }
QPushButton#headerBtn { background: transparent; border: 0; color: #94A3B8; font-size: 13px; padding: 2px 5px; }
QPushButton#headerBtn:hover { color: #F8FAFC; background: #1E293B; }
"""


def compute_node_status(online: bool, orch_enabled: bool, ollama_state: str, loaded: bool, busy: bool) -> tuple[str, str, str]:
    """Return (label, bg_hex, fg_hex) matching the standardized 5-state taxonomy."""
    if not online:
        return "NotAvailable", "#7F1D1D", "#FEE2E2"
    if not orch_enabled:
        return "NotEnabled", "#334155", "#CBD5E1"
    if ollama_state != "active":
        return "ON-(invoked)", "#1E3A5F", "#BFDBFE"
    if loaded and busy:
        return "ON-(running)", "#14532D", "#86EFAC"
    return "ON-(idle)", "#0F3E46", "#67E8F9"


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _load_local_node_token() -> str:
    env_tok = os.environ.get("FLEET_NODE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tok_path = Path.home() / ".config" / "fleet-v2" / "node.token"
    try:
        if tok_path.is_file():
            return tok_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {"X-Fleet-Control": "1"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if not _is_loopback_url(url):
        tok = _load_local_node_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@-]+$")
_SAFE_URL_RE = re.compile(r"^https?://[A-Za-z0-9._:\[\]-]+$")


def _launch_ollama_terminal(model: str, ollama_url: str = "") -> tuple[bool, str]:
    clean_model = model.strip() if model and model.strip() else ""
    clean_url = ollama_url.strip() if ollama_url and ollama_url.strip() else ""
    if clean_model and not _SAFE_MODEL_RE.match(clean_model):
        return False, f"Refusing unsafe model name: {clean_model!r}"
    if clean_url and not _SAFE_URL_RE.match(clean_url):
        return False, f"Refusing unsafe Ollama URL: {clean_url!r}"
    if os.name == "nt":
        ps_url = clean_url.replace("'", "''")
        ps_model = clean_model.replace("'", "''")
        inner = f"ollama run '{ps_model}'" if ps_model else "ollama list"
        ps_cmd = (f"$env:OLLAMA_HOST='{ps_url}'; " if ps_url else "") + inner
        env_cmd = (f'set "OLLAMA_HOST={clean_url}" && ' if clean_url else "") + (f"ollama run {clean_model}" if clean_model else "ollama list")
        for binary, argv in (
            ("wt", ["wt", "powershell", "-NoExit", "-Command", ps_cmd]),
            ("powershell", ["powershell", "-NoExit", "-Command", ps_cmd]),
            ("cmd", ["cmd", "/k", env_cmd]),
        ):
            if shutil.which(binary):
                try:
                    subprocess.Popen(
                        argv,
                        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010),
                    )
                    return True, f"Opened {binary}"
                except Exception as exc:
                    return False, f"{binary} failed: {exc}"
        return False, "No Windows terminal found (tried wt/powershell/cmd)"

    safe_model = shlex.quote(model.strip()) if model and model.strip() else ""
    env_prefix = f"OLLAMA_HOST={shlex.quote(ollama_url.strip())} " if ollama_url and ollama_url.strip() else ""
    cmd = f"{env_prefix}ollama run {safe_model}; exec bash" if safe_model else f"{env_prefix}ollama list; exec bash"
    for binary, argv in (
        ("ptyxis", ["ptyxis", "--", "bash", "-lc", cmd]),
        ("gnome-terminal", ["gnome-terminal", "--", "bash", "-lc", cmd]),
        ("x-terminal-emulator", ["x-terminal-emulator", "-e", "bash", "-lc", cmd]),
        ("konsole", ["konsole", "-e", "bash", "-lc", cmd]),
        ("xfce4-terminal", ["xfce4-terminal", "-e", f"bash -lc {shlex.quote(cmd)}"]),
        ("xterm", ["xterm", "-e", "bash", "-lc", cmd]),
    ):
        if shutil.which(binary):
            try:
                subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True, f"Opened {binary}"
            except Exception as exc:
                return False, f"{binary} failed: {exc}"
    return False, "No terminal emulator found (tried ptyxis/gnome-terminal/x-terminal-emulator/konsole/xfce4-terminal/xterm)"


class OrchestratorLinksGraph(W.QFrame):
    """Compact live animated Bezier graph showing all Orchestrators connected to this node."""

    _ORCH_COLORS = ("#38BDF8", "#91CF42", "#A78BFA", "#F59E0B", "#EC4899")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.setMinimumHeight(112)
        self.setMaximumHeight(168)
        self._node_name = "This Node"
        self._node_sub = "idle"
        self._orchs: list[dict[str, Any]] = []
        self._phase = 0.0
        self._timer = C.QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def _sync_anim_timer(self) -> None:
        has_active = any(bool(o.get("active") or o.get("probing")) for o in self._orchs)
        if self.isVisible() and has_active:
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_anim_timer()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.022) % 1.0
        if self.isVisible():
            self.update()
        else:
            self._timer.stop()

    def update_state(self, node_name: str, node_sub: str, orchestrators: list[dict[str, Any]]) -> None:
        self._node_name = str(node_name or "This Node")
        self._node_sub = str(node_sub or "idle")
        self._orchs = list(orchestrators or [])
        self._sync_anim_timer()
        self.update()

    @staticmethod
    def _bezier(p0: C.QPointF, p1: C.QPointF, p2: C.QPointF, p3: C.QPointF, t: float) -> C.QPointF:
        mt = 1.0 - t
        return C.QPointF(
            mt**3 * p0.x() + 3 * mt**2 * t * p1.x() + 3 * mt * t**2 * p2.x() + t**3 * p3.x(),
            mt**3 * p0.y() + 3 * mt**2 * t * p1.y() + 3 * mt * t**2 * p2.y() + t**3 * p3.y(),
        )

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        w, h = float(self.width()), float(self.height())

        # Header
        hf = p.font()
        hf.setPointSize(8)
        hf.setBold(True)
        p.setFont(hf)
        p.setPen(G.QColor("#94A3B8"))
        count = len(self._orchs)
        p.drawText(C.QRectF(6, 4, w - 12, 13), C.Qt.AlignCenter, f"CONNECTED ORCHESTRATORS ({count})")

        top_y = 22.0
        bot_y = h - 8.0
        inner_h = max(60.0, bot_y - top_y)
        cy = top_y + inner_h / 2.0

        pad_x = 8.0
        box_w = min(132.0, (w - 58.0) / 2.0)
        node_h = 38.0
        node_rect = C.QRectF(w - pad_x - box_w, cy - node_h / 2.0, box_w, node_h)

        # Build left orchestrator boxes
        shown = self._orchs[:4]
        orch_rects: list[tuple[dict[str, Any], C.QRectF, str]] = []
        if shown:
            n = len(shown)
            gap = 6.0
            oh = min(32.0, max(24.0, (inner_h - gap * max(0, n - 1)) / n))
            tot_h = n * oh + max(0, n - 1) * gap
            oy = cy - tot_h / 2.0
            for idx, o in enumerate(shown):
                orch_rects.append((o, C.QRectF(pad_x, oy, box_w, oh), self._ORCH_COLORS[idx % len(self._ORCH_COLORS)]))
                oy += oh + gap

        # Draw Bezier links (neon green) + live transfer particles when active
        for idx, (o, rect, col_hex) in enumerate(orch_rects):
            active = bool(o.get("active"))
            start = C.QPointF(rect.right(), rect.center().y())
            spread = (idx - (len(orch_rects) - 1) / 2.0) * 9.0 if len(orch_rects) > 1 else 0.0
            end = C.QPointF(node_rect.left(), node_rect.center().y() + spread)
            mx = (start.x() + end.x()) / 2.0
            c1, c2 = C.QPointF(mx, start.y()), C.QPointF(mx, end.y())
            path = G.QPainterPath(start)
            path.cubicTo(c1, c2, end)
            base_col = G.QColor("#39FF14")
            part_col = G.QColor(col_hex)
            glow = G.QColor(base_col)
            glow.setAlpha(60 if active else 30)
            p.setBrush(C.Qt.NoBrush)
            p.setPen(G.QPen(glow, 4.6 if active else 3.2, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawPath(path)
            p.setPen(G.QPen(base_col if active else G.QColor(57, 255, 20, 120), 1.9 if active else 1.2, C.Qt.SolidLine, C.Qt.RoundCap))
            p.drawPath(path)
            if active:
                p.setPen(C.Qt.NoPen)
                for k in range(3):
                    t = (self._phase + k / 3.0) % 1.0
                    pt = self._bezier(start, c1, c2, end, t)
                    p.setBrush(G.QColor(255, 255, 255, 230))
                    p.drawEllipse(pt, 2.7, 2.7)
                    p.setBrush(part_col)
                    p.drawEllipse(pt, 1.9, 1.9)

        # Draw orchestrator boxes (left)
        any_probing = any(bool(o.get("probing")) for o in shown)
        blink_on = int(self._phase * 10.0) % 2 == 0
        if orch_rects:
            for o, rect, col_hex in orch_rects:
                active = bool(o.get("active"))
                probing = bool(o.get("probing"))
                p.setBrush(G.QColor("#13281A" if active else "#111A26"))
                p.setPen(G.QPen(G.QColor("#39FF14" if active else "#2F6F31"), 1.8 if probing else (1.5 if active else 1.0)))
                p.drawRoundedRect(rect, 6, 6)
                p.setPen(C.Qt.NoPen)
                p.setBrush(G.QColor(col_hex))
                p.drawEllipse(C.QPointF(rect.left() + 8, rect.center().y()), 3.4, 3.4)
                tw = max(20.0, rect.width() - 18.0)
                f1 = p.font()
                f1.setPointSize(9)
                f1.setBold(True)
                p.setFont(f1)
                p.setPen(G.QColor("#F8FAFC"))
                title = p.fontMetrics().elidedText(str(o.get("name") or o.get("ip")), C.Qt.ElideRight, int(tw))
                p.drawText(C.QRectF(rect.left() + 15, rect.top() + 1, tw, rect.height() * 0.54), C.Qt.AlignVCenter | C.Qt.AlignLeft, title)
                f2 = p.font()
                f2.setPointSize(7)
                f2.setBold(False)
                p.setFont(f2)
                p.setPen(G.QColor("#39FF14" if probing else ("#86EFAC" if active else "#94A3B8")))
                sub_txt = "PROBE · AUTH OK" if probing else str(o.get("task") or ("ACTIVE" if active else f"{o.get('last_action', 'poll')} · {int(o.get('ago_s', 0))}s"))
                sub = p.fontMetrics().elidedText(sub_txt, C.Qt.ElideRight, int(tw))
                p.drawText(C.QRectF(rect.left() + 15, rect.top() + rect.height() * 0.5, tw, rect.height() * 0.45), C.Qt.AlignVCenter | C.Qt.AlignLeft, sub)
        else:
            f0 = p.font()
            f0.setPointSize(8)
            f0.setBold(False)
            p.setFont(f0)
            p.setPen(G.QColor("#64748B"))
            p.drawText(C.QRectF(pad_x, cy - 16, box_w, 32), C.Qt.AlignCenter | C.Qt.TextWordWrap, "No orchestrators\nconnected")

        # Draw local node box (right)
        p.setBrush(G.QColor("#162232"))
        p.setPen(G.QPen(G.QColor("#60A5FA"), 1.6))
        p.drawRoundedRect(node_rect, 7, 7)
        if any_probing and blink_on:
            fill = G.QColor("#39FF14")
            fill.setAlpha(48)
            p.setBrush(fill)
            p.setPen(G.QPen(G.QColor("#39FF14"), 2.2))
            p.drawRoundedRect(node_rect, 7, 7)
        p.setPen(C.Qt.NoPen)
        p.setBrush(G.QColor("#22C55E"))
        p.drawEllipse(C.QPointF(node_rect.left() + 8, node_rect.center().y()), 3.5, 3.5)
        ntw = max(20.0, node_rect.width() - 18.0)
        nf1 = p.font()
        nf1.setPointSize(9)
        nf1.setBold(True)
        p.setFont(nf1)
        p.setPen(G.QColor("#F8FAFC"))
        p.drawText(C.QRectF(node_rect.left() + 15, node_rect.top() + 3, ntw, 16), C.Qt.AlignVCenter | C.Qt.AlignLeft, p.fontMetrics().elidedText(self._node_name, C.Qt.ElideRight, int(ntw)))
        nf2 = p.font()
        nf2.setPointSize(7)
        nf2.setBold(False)
        p.setFont(nf2)
        p.setPen(G.QColor("#93C5FD"))
        p.drawText(C.QRectF(node_rect.left() + 15, node_rect.top() + 19, ntw, 15), C.Qt.AlignVCenter | C.Qt.AlignLeft, p.fontMetrics().elidedText(self._node_sub, C.Qt.ElideRight, int(ntw)))
        p.end()


class RadialGauge(W.QWidget):
    """Circular speedometer-style gauge for CPU, GPU, or RAM."""

    def __init__(self, label: str, accent: str, parent=None):
        super().__init__(parent)
        self._label = label
        self._accent = G.QColor(accent)
        self._value = 0.0
        self._sub = ""
        self._na = False
        self.setFixedSize(78, 78)

    def set_value(self, value: float, sub: str = "", na: bool = False) -> None:
        self._value = max(0.0, min(100.0, float(value)))
        self._sub = sub
        self._na = na
        self.update()

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        rect = C.QRectF(9, 8, 60, 60)
        start_deg = 225.0 * 16.0
        span_total = -270.0 * 16.0

        # Background arc
        pen_bg = G.QPen(G.QColor("#1E293B"), 6.5, C.Qt.SolidLine, C.Qt.RoundCap)
        p.setPen(pen_bg)
        p.drawArc(rect, int(start_deg), int(span_total))

        # Active value arc
        if not self._na and self._value > 0.5:
            pen_fg = G.QPen(self._accent, 6.5, C.Qt.SolidLine, C.Qt.RoundCap)
            p.setPen(pen_fg)
            p.drawArc(rect, int(start_deg), int(span_total * (self._value / 100.0)))

        # Center percentage
        p.setPen(G.QColor("#F8FAFC" if not self._na else "#64748B"))
        f = p.font()
        f.setPointSize(10)
        f.setBold(True)
        p.setFont(f)
        txt = "N/A" if self._na else f"{self._value:.0f}%"
        p.drawText(C.QRectF(0, 22, 78, 22), C.Qt.AlignCenter, txt)

        # Label underneath center
        f2 = p.font()
        f2.setPointSize(7)
        f2.setBold(True)
        p.setFont(f2)
        p.setPen(G.QColor("#94A3B8"))
        p.drawText(C.QRectF(0, 42, 78, 14), C.Qt.AlignCenter, self._label)

        # Compact bottom sub-label
        if self._sub:
            f3 = p.font()
            f3.setPointSize(6)
            f3.setBold(False)
            p.setFont(f3)
            p.setPen(G.QColor("#64748B"))
            p.drawText(C.QRectF(0, 62, 78, 14), C.Qt.AlignCenter, self._sub)
        p.end()


class TempBar(W.QWidget):
    """Vertical red thermometer bar displaying CPU/GPU temperature (°C)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._temp: float | None = None
        self.setFixedSize(36, 78)

    def set_temp(self, temp_c: float | None) -> None:
        self._temp = float(temp_c) if isinstance(temp_c, (int, float)) else None
        self.update()

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        track = C.QRectF(13, 16, 10, 46)
        p.setPen(C.Qt.NoPen)
        p.setBrush(G.QColor("#1E293B"))
        p.drawRoundedRect(track, 5, 5)

        if self._temp is not None:
            pct = max(0.05, min(1.0, (self._temp - 20.0) / 80.0))  # 20°C..100°C scale
            fh = track.height() * pct
            fill = C.QRectF(track.x(), track.bottom() - fh, track.width(), fh)
            grad = G.QLinearGradient(0, track.bottom(), 0, track.top())
            grad.setColorAt(0.0, G.QColor("#F97316"))
            grad.setColorAt(0.6, G.QColor("#EF4444"))
            grad.setColorAt(1.0, G.QColor("#DC2626"))
            p.setBrush(grad)
            p.drawRoundedRect(fill, 5, 5)
            txt = f"{self._temp:.0f}°C"
            color = G.QColor("#FCA5A5")
        else:
            txt = "—°C"
            color = G.QColor("#64748B")

        f = p.font()
        f.setPointSize(7)
        f.setBold(True)
        p.setFont(f)
        p.setPen(color)
        p.drawText(C.QRectF(0, 1, 36, 13), C.Qt.AlignCenter, txt)

        f2 = p.font()
        f2.setPointSize(6)
        f2.setBold(True)
        p.setFont(f2)
        p.setPen(G.QColor("#94A3B8"))
        p.drawText(C.QRectF(0, 63, 36, 13), C.Qt.AlignCenter, "TEMP")
        p.end()


class MiniActivityBar(W.QWidget):
    """Compact 30 FPS command/activity loading bar for the Node Widget."""

    def __init__(self, height: int = 5, parent=None):
        super().__init__(parent)
        self._mode = "idle"
        self._color = G.QColor("#38BDF8")
        self._value = 0.0
        self._phase = 0.0
        self.setFixedHeight(height)
        self._timer = C.QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.032) % 1.0
        if self.isVisible():
            self.update()
        else:
            self._timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._mode in ("loading", "active") and not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def set_state(self, mode: str, color: str, value: float = 0.0) -> None:
        self._mode = mode
        self._color = G.QColor(color)
        self._value = max(0.0, min(100.0, value))
        if mode in ("loading", "active") and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:
        p = G.QPainter(self)
        p.setRenderHint(G.QPainter.Antialiasing)
        r = C.QRectF(self.rect())
        rad = r.height() / 2.0
        p.setPen(C.Qt.NoPen)
        p.setBrush(G.QColor("#0F172A"))
        p.drawRoundedRect(r, rad, rad)
        if self._mode == "loading":
            bw = max(36.0, r.width() * 0.36)
            pos = self._phase * (r.width() + bw) - bw
            g = G.QLinearGradient(pos, 0, pos + bw, 0)
            c0 = G.QColor(self._color); c0.setAlpha(25)
            c1 = G.QColor(self._color); c1.setAlpha(250)
            g.setColorAt(0.0, c0); g.setColorAt(0.5, c1); g.setColorAt(1.0, c0)
            p.setClipRect(r); p.setBrush(g)
            p.drawRoundedRect(C.QRectF(pos, 0, bw, r.height()), rad, rad)
        elif self._mode == "active":
            fw = max(16.0, r.width() * max(0.25, self._value / 100.0))
            p.setBrush(self._color)
            p.drawRoundedRect(C.QRectF(0, 0, fw, r.height()), rad, rad)
            sw = max(18.0, fw * 0.35)
            pos = self._phase * (fw + sw) - sw
            g = G.QLinearGradient(pos, 0, pos + sw, 0)
            g.setColorAt(0.0, G.QColor(255, 255, 255, 0))
            g.setColorAt(0.5, G.QColor(255, 255, 255, 130))
            g.setColorAt(1.0, G.QColor(255, 255, 255, 0))
            p.setClipRect(C.QRectF(0, 0, fw, r.height())); p.setBrush(g)
            p.drawRoundedRect(C.QRectF(pos, 0, sw, r.height()), rad, rad)
        elif self._value > 0:
            c = G.QColor(self._color); c.setAlpha(110)
            p.setBrush(c)
            p.drawRoundedRect(C.QRectF(0, 0, max(6.0, r.width() * self._value / 100.0), r.height()), rad, rad)
        p.end()


class NodeWidget(W.QWidget):
    _snapshot_ready = C.Signal(dict)
    _action_done = C.Signal(str, bool)

    def __init__(self, agent_url: str = DEFAULT_AGENT_URL, parent=None, show_tray: bool = True):
        super().__init__(parent)
        self.agent_url = agent_url.rstrip("/")
        self._drag_pos: C.QPoint | None = None
        self._last_models: list[str] = []
        self._last_loaded: str = ""
        self._pending_until = 0.0
        self._slide_anim: C.QPropertyAnimation | None = None
        self.graph_win: W.QWidget | None = None
        self._pending_color = "#38BDF8"
        self._orch_enabled = True
        self._ollama_url = "http://127.0.0.1:11434"

        self.setWindowTitle("Fleet Node Monitor")
        self.setWindowFlags(C.Qt.FramelessWindowHint | C.Qt.WindowStaysOnTopHint | C.Qt.Window)
        self.setAttribute(C.Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(376)
        self.setStyleSheet(NODE_STYLE)
        self._tray = self._setup_tray() if show_tray else None

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        surface = W.QFrame()
        surface.setObjectName("surface")
        outer.addWidget(surface)

        layout = W.QVBoxLayout(surface)
        layout.setContentsMargins(10, 9, 10, 10)
        layout.setSpacing(7)

        # Header
        header = W.QHBoxLayout()
        header.setSpacing(6)
        self.title_lbl = W.QLabel("Fleet Node")
        self.title_lbl.setObjectName("title")
        header.addWidget(self.title_lbl)
        self.status_badge = W.QLabel("NotAvailable")
        self.status_badge.setStyleSheet("background: #7F1D1D; color: #FEE2E2; border-radius: 5px; padding: 2px 6px; font-size: 9.5px; font-weight: 700;")
        header.addWidget(self.status_badge)
        header.addStretch(1)
        self.graph_btn = W.QPushButton("Graph ▾")
        self.graph_btn.setObjectName("headerBtn")
        self.graph_btn.setCheckable(True)
        self.graph_btn.setChecked(False)
        self.graph_btn.setToolTip("Expand/collapse live connected orchestrators graph")
        self.graph_btn.clicked.connect(self._on_toggle_graph)
        header.addWidget(self.graph_btn)
        self.refresh_btn = W.QPushButton("↻")
        self.refresh_btn.setObjectName("headerBtn")
        self.refresh_btn.setToolTip("Check availability & refresh installed models")
        self.refresh_btn.clicked.connect(self._on_refresh)
        header.addWidget(self.refresh_btn)
        self.pin_btn = W.QPushButton("On Top")
        self.pin_btn.setObjectName("headerBtn")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(True)
        self.pin_btn.setToolTip("Toggle Always on Top")
        self.pin_btn.clicked.connect(self._on_toggle_pin)
        self._style_pin_btn(True)
        header.addWidget(self.pin_btn)
        min_btn = W.QPushButton("−")
        min_btn.setObjectName("headerBtn")
        min_btn.clicked.connect(self.showMinimized)
        header.addWidget(min_btn)
        close_btn = W.QPushButton("×")
        close_btn.setObjectName("headerBtn")
        close_btn.setToolTip("Hide to system tray (use tray icon → Quit to exit)")
        close_btn.clicked.connect(self.hide)
        header.addWidget(close_btn)
        layout.addLayout(header)

        # Collapsible live Connected Orchestrators topology graph
        self.orch_graph = OrchestratorLinksGraph()
        self.orch_graph.hide()
        layout.addWidget(self.orch_graph)

        # Speedometer Gauges + Vertical Red Temp Bar
        gauge_card = W.QFrame()
        gauge_card.setObjectName("card")
        gl = W.QHBoxLayout(gauge_card)
        gl.setContentsMargins(8, 6, 8, 6)
        gl.setSpacing(4)
        self.cpu_gauge = RadialGauge("CPU", "#38BDF8")
        self.gpu_gauge = RadialGauge("GPU", "#A78BFA")
        self.ram_gauge = RadialGauge("RAM", "#34D399")
        self.temp_bar = TempBar()
        gl.addWidget(self.cpu_gauge)
        gl.addWidget(self.gpu_gauge)
        gl.addWidget(self.ram_gauge)
        gl.addWidget(self.temp_bar)
        layout.addWidget(gauge_card)

        # Active user strip (only which system name & IP is using this node)
        user_strip = W.QFrame()
        user_strip.setObjectName("userStrip")
        ul = W.QHBoxLayout(user_strip)
        ul.setContentsMargins(9, 6, 9, 6)
        self.user_dot = W.QLabel("●")
        self.user_dot.setStyleSheet("color: #64748B; font-size: 10px;")
        ul.addWidget(self.user_dot)
        self.user_lbl = W.QLabel("Idle — no active user")
        self.user_lbl.setStyleSheet("color: #CBD5E1; font-size: 11px;")
        ul.addWidget(self.user_lbl, 1)
        layout.addWidget(user_strip)

        # Control card
        ctrl = W.QFrame()
        ctrl.setObjectName("card")
        cl = W.QVBoxLayout(ctrl)
        cl.setContentsMargins(9, 8, 9, 8)
        cl.setSpacing(6)

        # Orchestrator Engagement Toggle Button (replaces checkbox)
        self.orch_btn = W.QPushButton("ORCHESTRATOR: ENABLED")
        self.orch_btn.setCheckable(True)
        self.orch_btn.setChecked(True)
        self.orch_btn.clicked.connect(self._on_orch_toggle_btn)
        self._style_orch_btn(True)
        cl.addWidget(self.orch_btn)

        # Loaded model indicator
        meta = W.QHBoxLayout()
        self.svc_lbl = W.QLabel("Ollama: —")
        self.svc_lbl.setObjectName("muted")
        meta.addWidget(self.svc_lbl)
        meta.addStretch(1)
        self.loaded_lbl = W.QLabel("Loaded: none")
        self.loaded_lbl.setObjectName("muted")
        meta.addWidget(self.loaded_lbl)
        cl.addLayout(meta)

        # Model selector + Load / Unload
        mrow = W.QHBoxLayout()
        mrow.setSpacing(4)
        self.model_combo = W.QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.view().setMinimumWidth(240)
        self.model_combo.view().window().setWindowOpacity(0.94)
        mrow.addWidget(self.model_combo, 1)
        self.load_model_btn = W.QPushButton("Load")
        self.load_model_btn.setObjectName("loadBtn")
        self.load_model_btn.clicked.connect(self._on_load_model)
        mrow.addWidget(self.load_model_btn)
        self.unload_model_btn = W.QPushButton("Unload")
        self.unload_model_btn.setObjectName("unloadBtn")
        self.unload_model_btn.clicked.connect(self._on_unload_model)
        mrow.addWidget(self.unload_model_btn)
        cl.addLayout(mrow)

        # Start / Stop + Launch Terminal
        brow = W.QHBoxLayout()
        brow.setSpacing(5)
        self.start_btn = W.QPushButton("Start")
        self.start_btn.setObjectName("startBtn")
        self.start_btn.clicked.connect(self._on_start_service)
        brow.addWidget(self.start_btn)
        self.stop_btn = W.QPushButton("Stop")
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.clicked.connect(self._on_stop_service)
        brow.addWidget(self.stop_btn)
        self.term_btn = W.QPushButton("Terminal")
        self.term_btn.setObjectName("termBtn")
        self.term_btn.setEnabled(False)
        self.term_btn.setToolTip("Disable Orchestrator to interact via local Ollama terminal")
        self.term_btn.clicked.connect(self._on_launch_terminal)
        brow.addWidget(self.term_btn)
        cl.addLayout(brow)

        # Compact animated bar
        self.activity_bar = MiniActivityBar(height=5)
        cl.addWidget(self.activity_bar)

        self.feedback_lbl = W.QLabel("")
        self.feedback_lbl.setStyleSheet("font-size: 10px; color: #93C5FD;")
        self.feedback_lbl.hide()
        cl.addWidget(self.feedback_lbl)
        layout.addWidget(ctrl)

        self._snapshot_ready.connect(self.apply_snapshot)
        self._action_done.connect(self._show_feedback)

        self._poll_inflight = False
        self._poll_timer = C.QTimer(self)
        self._poll_timer.setInterval(2500)
        self._poll_timer.timeout.connect(self.poll_async)
        self._poll_timer.start()
        self.poll_async()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, "_poll_timer") and not self._poll_timer.isActive():
            self._poll_timer.start()
            self.poll_async()

    def hideEvent(self, event) -> None:
        if hasattr(self, "_poll_timer"):
            self._poll_timer.stop()
        super().hideEvent(event)

    def _setup_tray(self) -> W.QSystemTrayIcon | None:
        if not W.QSystemTrayIcon.isSystemTrayAvailable():
            return None
        pix = G.QPixmap(160, 48)
        pix.fill(C.Qt.transparent)
        p = G.QPainter(pix)
        p.setRenderHint(G.QPainter.Antialiasing)
        p.setBrush(G.QColor("#0E141B"))
        p.setPen(G.QPen(G.QColor("#22C55E"), 4))
        p.drawRoundedRect(3, 3, 154, 42, 12, 12)
        p.setPen(C.Qt.NoPen)
        p.setBrush(G.QColor("#22C55E"))
        p.drawEllipse(13, 17, 14, 14)
        p.setPen(G.QColor("#F8FAFC"))
        f = p.font(); f.setPixelSize(20); f.setBold(True); p.setFont(f)
        p.drawText(C.QRectF(30, 3, 124, 42), C.Qt.AlignCenter, "Fleet-Control")
        p.end()

        tray = W.QSystemTrayIcon(G.QIcon(pix), self)
        tray.setToolTip("Fleet-Control (Node)")
        menu = W.QMenu()
        act_show = menu.addAction("Show")
        act_show.triggered.connect(lambda: (self.showNormal(), self.raise_(), self.activateWindow()))
        act_ref = menu.addAction("Refresh")
        act_ref.triggered.connect(self._on_refresh)
        self._tray_pin_act = menu.addAction("Always on Top")
        self._tray_pin_act.setCheckable(True)
        self._tray_pin_act.setChecked(True)
        self._tray_pin_act.triggered.connect(lambda checked: (self.pin_btn.setChecked(checked), self._on_toggle_pin()))
        menu.addSeparator()
        act_quit = menu.addAction("Quit")
        act_quit.triggered.connect(W.QApplication.quit)
        tray.setContextMenu(menu)
        tray.activated.connect(lambda reason: (self.hide() if self.isVisible() else (self.showNormal(), self.raise_(), self.activateWindow())) if reason == W.QSystemTrayIcon.Trigger else None)
        tray.show()
        return tray

    def _anchor_pos(self) -> C.QPoint:
        if self.graph_win is not None and self.graph_win.isVisible():
            return C.QPoint(self.graph_win.x(), self.graph_win.y() + self.graph_win.height() - 2)
        screen = W.QApplication.primaryScreen()
        geo = screen.availableGeometry() if screen else C.QRect(0, 0, 1920, 1080)
        return C.QPoint(geo.left() + 14, geo.top() + 12)

    def slide_down(self) -> None:
        self.adjustSize()
        target = self._anchor_pos()
        if self._slide_anim and self._slide_anim.state() == C.QAbstractAnimation.Running:
            self._slide_anim.stop()
        # Move & show synchronously so GNOME Wayland/XWayland maps cleanly on first click
        self.move(target)
        self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def slide_up(self) -> None:
        if not self.isVisible():
            return
        start = self.pos()
        end = C.QPoint(start.x(), start.y() - 32)
        if self._slide_anim and self._slide_anim.state() == C.QAbstractAnimation.Running:
            self._slide_anim.stop()
        anim = C.QPropertyAnimation(self, b"pos", self)
        anim.setDuration(190)
        anim.setStartValue(start)
        anim.setEndValue(end)
        anim.setEasingCurve(C.QEasingCurve.InCubic)
        anim.finished.connect(self.hide)
        self._slide_anim = anim
        anim.start()

    def _on_toggle_graph(self) -> None:
        expand = self.graph_btn.isChecked()
        self.graph_btn.setText("Graph ▴" if expand else "Graph ▾")
        self.orch_graph.setVisible(expand)
        self.adjustSize()

    def _style_pin_btn(self, on_top: bool) -> None:
        if on_top:
            self.pin_btn.setText("On Top")
            self.pin_btn.setStyleSheet("background: #1E3A5F; border: 1px solid #3B82F6; color: #BFDBFE; border-radius: 5px; font-size: 9.5px; font-weight: 700; padding: 2px 6px;")
        else:
            self.pin_btn.setText("Float")
            self.pin_btn.setStyleSheet("background: #1E293B; border: 1px solid #334155; color: #94A3B8; border-radius: 5px; font-size: 9.5px; font-weight: 600; padding: 2px 6px;")

    def _on_toggle_pin(self) -> None:
        on_top = self.pin_btn.isChecked()
        self._style_pin_btn(on_top)
        if hasattr(self, "_tray_pin_act") and self._tray_pin_act is not None:
            self._tray_pin_act.blockSignals(True)
            self._tray_pin_act.setChecked(on_top)
            self._tray_pin_act.blockSignals(False)
        flags = self.windowFlags()
        if on_top:
            flags |= C.Qt.WindowStaysOnTopHint
        else:
            flags &= ~C.Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.show()

    def _style_orch_btn(self, enabled: bool) -> None:
        if enabled:
            self.orch_btn.setText("●  ORCHESTRATOR: ENGAGED")
            self.orch_btn.setStyleSheet(
                "background: #14532D; border: 1px solid #22C55E; color: #DCFCE7; border-radius: 7px; padding: 5px 10px; font-weight: 700; font-size: 10.5px;"
            )
        else:
            self.orch_btn.setText("○  ORCHESTRATOR: DISABLED (LOCAL)")
            self.orch_btn.setStyleSheet(
                "background: #451A03; border: 1px solid #F59E0B; color: #FEF3C7; border-radius: 7px; padding: 5px 10px; font-weight: 700; font-size: 10.5px;"
            )

    def _set_pending(self, color: str) -> None:
        self._pending_until = time.monotonic() + 1.25
        self._pending_color = color
        self.activity_bar.set_state("loading", color)

    def _show_feedback(self, msg: str, ok: bool) -> None:
        self.feedback_lbl.setStyleSheet(f"font-size: 10px; color: {'#86EFAC' if ok else '#FCA5A5'};")
        self.feedback_lbl.setText(msg)
        self.feedback_lbl.show()
        C.QTimer.singleShot(3500, self.feedback_lbl.hide)

    def _run_async(self, fn) -> None:
        def _worker():
            try:
                msg, ok = fn()
                self._action_done.emit(msg, ok)
            except Exception as exc:
                self._action_done.emit(str(exc), False)
            self.poll_async()

        threading.Thread(target=_worker, daemon=True).start()

    def _on_orch_toggle_btn(self) -> None:
        enabled = self.orch_btn.isChecked()
        self._orch_enabled = enabled
        self._style_orch_btn(enabled)
        self.term_btn.setEnabled(not enabled)
        self._set_pending("#22C55E" if enabled else "#F59E0B")
        self._run_async(
            lambda: (
                "Orchestrator " + ("engaged" if enabled else "disabled — terminal unlocked"),
                bool(_http_json(f"{self.agent_url}/v1/control", "POST", {"orchestrator_control_enabled": enabled}).get("ok")),
            )
        )

    def _on_refresh(self) -> None:
        self._set_pending("#38BDF8")
        self._show_feedback("Checking availability & fetching models…", True)
        self.poll_async()

    def _on_start_service(self) -> None:
        self._set_pending("#22C55E")
        self._show_feedback("Starting ollama.service…", True)
        self._run_async(
            lambda: (
                (r := _http_json(f"{self.agent_url}/v1/ollama/start", "POST", {}, timeout=30.0)).get("message") or r.get("error", "done"),
                bool(r.get("ok")),
            )
        )

    def _on_stop_service(self) -> None:
        self._set_pending("#EF4444")
        self._show_feedback("Stopping ollama.service…", True)
        self._run_async(
            lambda: (
                (r := _http_json(f"{self.agent_url}/v1/ollama/stop", "POST", {}, timeout=30.0)).get("message") or r.get("error", "done"),
                bool(r.get("ok")),
            )
        )

    def _on_load_model(self) -> None:
        model = self.model_combo.currentText().strip()
        if not model:
            self._show_feedback("No model selected — click ↻ Refresh first", False)
            return
        self._set_pending("#A78BFA")
        self._show_feedback(f"Loading {model}…", True)
        self._run_async(
            lambda: (
                (r := _http_json(f"{self.agent_url}/v1/ollama/model", "POST", {"model": model}, timeout=120.0)).get("message") or r.get("error", "done"),
                bool(r.get("ok")),
            )
        )

    def _on_unload_model(self) -> None:
        model = self.model_combo.currentText().strip()
        self._set_pending("#F59E0B")
        self._show_feedback(f"Unloading {model or 'models'}…", True)
        self._run_async(
            lambda: (
                (r := _http_json(f"{self.agent_url}/v1/ollama/unload", "POST", {"model": model} if model else {}, timeout=30.0)).get("message") or r.get("error", "done"),
                bool(r.get("ok")),
            )
        )

    def _on_launch_terminal(self) -> None:
        model = self.model_combo.currentText().strip()
        ok, msg = _launch_ollama_terminal(model, self._ollama_url)
        self._show_feedback(msg, ok)

    def poll_async(self) -> None:
        if self._poll_inflight:
            return
        self._poll_inflight = True

        def _fetch():
            try:
                snap = _http_json(f"{self.agent_url}/v1/status?peers=0", "GET", timeout=3.0)
                self._snapshot_ready.emit(snap)
            except Exception as exc:
                self._snapshot_ready.emit({"online": False, "error": str(exc)})
            finally:
                self._poll_inflight = False

        threading.Thread(target=_fetch, daemon=True).start()

    def apply_snapshot(self, snap: dict[str, Any]) -> None:
        online = bool(snap.get("online"))
        if not online:
            lbl, bg, fg = compute_node_status(False, False, "offline", False, False)
            self.status_badge.setText(lbl)
            self.status_badge.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 5px; padding: 2px 6px; font-size: 9.5px; font-weight: 700;")
            self.user_lbl.setText("Node Agent unreachable")
            self.user_dot.setStyleSheet("color: #EF4444; font-size: 10px;")
            return

        self.title_lbl.setText(snap.get("node_name") or snap.get("node_id") or "Fleet Node")
        ollama = snap.get("ollama") or {}
        if ollama.get("url"):
            self._ollama_url = str(ollama["url"]).strip()
        svc = ollama.get("service_state", "unknown")
        loaded = ollama.get("loaded_models") or []
        installed = ollama.get("installed_models") or []
        orch_on = bool(snap.get("orchestrator_control_enabled", True))
        claim = snap.get("active_claim") or {}
        busy = bool(claim.get("user"))

        lbl, bg, fg = compute_node_status(True, orch_on, svc, bool(loaded), busy)
        self.status_badge.setText(lbl)
        self.status_badge.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 5px; padding: 2px 6px; font-size: 9.5px; font-weight: 700;")

        self.svc_lbl.setText(f"Ollama: {'RUNNING' if svc == 'active' else 'STOPPED'}")
        loaded_name = loaded[0] if loaded else ""
        self.loaded_lbl.setText(f"Loaded: {loaded_name}" if loaded_name else "No model loaded")

        if installed != self._last_models:
            cur = self.model_combo.currentText()
            self.model_combo.blockSignals(True)
            self.model_combo.clear()
            if installed:
                self.model_combo.addItems(installed)
                if loaded_name and loaded_name in installed:
                    self.model_combo.setCurrentText(loaded_name)
                elif cur in installed:
                    self.model_combo.setCurrentText(cur)
            self.model_combo.blockSignals(False)
            self._last_models = list(installed)
            self._last_loaded = loaded_name
        elif loaded_name != self._last_loaded and not self.model_combo.view().isVisible():
            # Keep dropdown synced whenever EITHER widget loads/unloads a model
            if loaded_name and loaded_name in installed:
                self.model_combo.blockSignals(True)
                self.model_combo.setCurrentText(loaded_name)
                self.model_combo.blockSignals(False)
            self._last_loaded = loaded_name

        self.load_model_btn.setEnabled(bool(installed) or bool(self.model_combo.currentText().strip()))
        self.unload_model_btn.setEnabled(bool(loaded))
        if svc == "active" and not installed:
            self.loaded_lbl.setText("Loaded: none (0 models found)")

        if self._orch_enabled != orch_on:
            self._orch_enabled = orch_on
            self.orch_btn.blockSignals(True)
            self.orch_btn.setChecked(orch_on)
            self.orch_btn.blockSignals(False)
            self._style_orch_btn(orch_on)
        self.term_btn.setEnabled(not orch_on)

        # Active user: strictly name + IP
        if claim.get("user"):
            ip_txt = f" ({claim['ip']})" if claim.get("ip") else ""
            self.user_lbl.setText(f"Used by: {claim['user']}{ip_txt}")
            self.user_dot.setStyleSheet("color: #22C55E; font-size: 10px;")
        else:
            self.user_lbl.setText("Idle — no active user")
            self.user_dot.setStyleSheet("color: #64748B; font-size: 10px;")

        # Speedometer gauges + thermometer
        m = snap.get("metrics") or {}
        cpu = float(m.get("cpu_percent", 0.0))
        self.cpu_gauge.set_value(cpu)

        ram = m.get("ram") or {}
        self.ram_gauge.set_value(float(ram.get("percent", 0.0)), f"{ram.get('used_gb', 0):.0f}/{ram.get('total_gb', 0):.0f}G")

        gpu = m.get("gpu") or {}
        if gpu.get("available"):
            self.gpu_gauge.set_value(float(gpu.get("util_percent", 0.0)), f"{gpu.get('vram_used_gb', 0):.1f}/{gpu.get('vram_total_gb', 0):.0f}G")
        else:
            self.gpu_gauge.set_value(0.0, "CPU only", na=True)

        temp_c = m.get("temp_c")
        if temp_c is None and isinstance(gpu.get("temp_c"), (int, float)):
            temp_c = gpu["temp_c"]
        self.temp_bar.set_temp(temp_c)

        # Update connected orchestrators graph
        orchs = snap.get("orchestrators") or []
        node_sub = str(loaded[0]) if loaded else ("ON-(idle)" if svc == "active" else "ON-(invoked)")
        self.orch_graph.update_state(str(snap.get("node_name") or "This Node"), node_sub, orchs)

        if time.monotonic() >= self._pending_until:
            if busy and loaded:
                self.activity_bar.set_state("active", "#22C55E", max(cpu, float(gpu.get("util_percent", 0.0))))
            elif svc == "active" and loaded:
                self.activity_bar.set_state("idle", "#38BDF8", 25.0)
            else:
                self.activity_bar.set_state("idle", "#475569", 0.0)

        self.adjustSize()

    def mousePressEvent(self, event: G.QMouseEvent) -> None:
        if event.button() == C.Qt.LeftButton:
            wh = self.windowHandle()
            if wh and wh.startSystemMove():
                return
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event: G.QMouseEvent) -> None:
        if self._drag_pos is not None and event.buttons() & C.Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, event: G.QMouseEvent) -> None:
        self._drag_pos = None


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenCode Fleet v2 Node Widget")
    parser.add_argument("--agent-url", default=os.environ.get("FLEET_AGENT_URL", DEFAULT_AGENT_URL))
    args = parser.parse_args()
    app = W.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    w = NodeWidget(args.agent_url)
    w.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
