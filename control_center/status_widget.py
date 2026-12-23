"""Standalone floating LLM Status widget with rich per-LLM cards, live activity bars,
real Start/Stop/Load/Unload service controls, and tactile visual button feedback."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable, Optional

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from .cloud_supervisor import SupervisorMode
from .fleet import lifecycle

CARD_COLORS = {
    "openai": "#A78BFA",
    "nvidia": "#91CF42",
    "asus": "#22B994",
    "i7": "#3999EC",
    "i9": "#E8A23B",
    "gpu2": "#6C5CE7",
}

STATUS_STYLE = """
QWidget { color: #E2E8F0; font-family: Ubuntu Sans, Sans-Serif; font-size: 12px; }
QFrame#surface {
    background: #10151D;
    border: 1px solid #223042;
    border-radius: 18px;
}
QFrame#llmCard {
    background: #18222E;
    border: 1px solid #243345;
    border-radius: 12px;
}
QFrame#llmCard:hover {
    border: 1px solid #31465F;
}
QFrame#detailPanel {
    background: #131B26;
    border: 1px solid #202E3F;
    border-radius: 8px;
}
QWidget#cardsContainer { background: transparent; }
QLabel { background: transparent; border: 0; }
QLabel#secondary { color: #94A3B8; font-size: 11px; }
QLabel#detailText { color: #CBD5E1; font-size: 11px; }
QLabel#cardFeedback { color: #94A3B8; font-size: 10px; }
QComboBox {
    background: #223040;
    border: 1px solid #31445A;
    border-radius: 7px;
    padding: 4px 8px;
    color: #E2E8F0;
}
QComboBox::drop-down { border: 0; width: 18px; }
QComboBox QAbstractItemView {
    background: #1B2634;
    border: 1px solid #31445A;
    selection-background-color: #2D4A68;
    color: #E2E8F0;
}
QScrollArea { background: transparent; border: 0; }
QScrollBar:vertical { background: #10151D; width: 5px; margin: 2px 0; }
QScrollBar::handle:vertical { background: #334356; border-radius: 2px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QCheckBox#slotCheck {
    spacing: 4px;
    background: transparent;
}
QCheckBox#slotCheck::indicator {
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1.5px solid #475569;
    background: #0F172A;
}
QCheckBox#slotCheck::indicator:hover {
    border: 1.5px solid #94A3B8;
}
QCheckBox#slotCheck::indicator:checked {
    border: 1.5px solid #22B994;
    background: #1B6B53;
}
QToolTip {
    background: #1E2B3A;
    color: #E2E8F0;
    border: 1px solid #38506A;
    border-radius: 6px;
    padding: 4px 6px;
}
"""


def _fmt_num(val, suffix: str = "", digits: int = 1) -> str:
    if val is None:
        return "—"
    if isinstance(val, float):
        return f"{val:.{digits}f}{suffix}"
    return f"{val}{suffix}"


def _fmt_reset(reset_ts) -> str:
    if not reset_ts:
        return ""
    if isinstance(reset_ts, (int, float)):
        delta = max(0, int(reset_ts - time.time()))
        if delta <= 0:
            return "soon"
        days, rem = divmod(delta, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        if days > 0:
            return f"in {days}d {hours}h"
        if hours > 0:
            return f"in {hours}h {mins}m"
        return f"in {mins}m"
    return str(reset_ts)


class FeedbackButton(W.QPushButton):
    """Tactile button with pressed/pending/success/error colors, glow shadow, and spinner."""

    # Thread-safe signal to marshal backend worker completions back onto Qt's UI thread
    _done_signal = C.Signal(bool, str)

    SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

    VARIANTS = {
        "start": {
            "bg": "#1B3B34",
            "hover": "#235045",
            "pressed": "#2A6B5B",
            "border": "#2D7A67",
            "text": "#6EE7B7",
            "glow": "#22B994",
        },
        "stop": {
            "bg": "#3E2029",
            "hover": "#542936",
            "pressed": "#743044",
            "border": "#88384D",
            "text": "#FCA5A5",
            "glow": "#EF4444",
        },
        "neutral": {
            "bg": "#233140",
            "hover": "#2D4054",
            "pressed": "#3A5570",
            "border": "#364C63",
            "text": "#E2E8F0",
            "glow": "#60A5FA",
        },
    }

    def __init__(
        self,
        label: str,
        tooltip: str = "",
        variant: str = "neutral",
        compact: bool = False,
        parent: Optional[W.QWidget] = None,
    ):
        super().__init__(label, parent)
        self._base_label = label
        self._base_tooltip = tooltip
        self._variant = variant if variant in self.VARIANTS else "neutral"
        self._compact = compact
        self._state = "idle"  # idle | pressed | pending | success | error
        self._spin_idx = 0
        self._pulse_phase = 0
        self._allowed = True
        self._disabled_reason = ""

        self.setToolTip(tooltip)
        self.setCursor(C.Qt.PointingHandCursor)
        self.setFixedHeight(24 if compact else 27)
        if compact:
            self.setMinimumWidth(26)

        # Drop-shadow glow for push/pending/result feedback
        self._shadow = W.QGraphicsDropShadowEffect(self)
        self._shadow.setOffset(0, 0)
        self._shadow.setBlurRadius(0)
        self._shadow.setColor(G.QColor(0, 0, 0, 0))
        self.setGraphicsEffect(self._shadow)

        self._spin_timer = C.QTimer(self)
        self._spin_timer.setInterval(95)
        self._spin_timer.timeout.connect(self._tick_spinner)

        self._reset_timer = C.QTimer(self)
        self._reset_timer.setSingleShot(True)
        self._reset_timer.timeout.connect(self._reset_to_idle)

        self._done_signal.connect(self._on_backend_done)
        self._apply_visuals()

    @property
    def visual_state(self) -> str:
        return self._state

    def set_allowed(self, allowed: bool, reason: str = ""):
        self._allowed = bool(allowed)
        self._disabled_reason = reason
        if self._state != "pending":
            self.setEnabled(self._allowed)
            if not self._allowed and reason:
                self.setToolTip(f"{self._base_tooltip} · {reason}")
            elif self._state == "idle":
                self.setToolTip(self._base_tooltip)
            self._apply_visuals()

    def begin_pending(self, tooltip: str = ""):
        """Transition into active/pending state with spinner and glowing shadow."""
        self._reset_timer.stop()
        self._state = "pending"
        self._spin_idx = 0
        self.setEnabled(False)
        if tooltip:
            self.setToolTip(tooltip)
        self._spin_timer.start()
        self._apply_visuals()

    def complete_from_thread(self, ok: bool, message: str = ""):
        """Safe to call from any background worker thread."""
        self._done_signal.emit(ok, message)

    def _on_backend_done(self, ok: bool, message: str):
        self._spin_timer.stop()
        self._state = "success" if ok else "error"
        self.setEnabled(self._allowed)
        if message:
            self.setToolTip(f"{self._base_tooltip} · {message}")
        self._apply_visuals()
        self._reset_timer.start(2400 if ok else 3600)

    def _reset_to_idle(self):
        if self._state in ("success", "error", "pressed"):
            self._state = "idle"
            self.setEnabled(self._allowed)
            self.setToolTip(
                f"{self._base_tooltip} · {self._disabled_reason}"
                if (not self._allowed and self._disabled_reason)
                else self._base_tooltip
            )
            self._apply_visuals()

    def _tick_spinner(self):
        self._spin_idx = (self._spin_idx + 1) % len(self.SPINNER)
        self._pulse_phase = (self._pulse_phase + 1) % 8
        frame = self.SPINNER[self._spin_idx]
        self.setText(f"{frame}" if self._compact and len(self._base_label) <= 2 else f"{frame} {self._base_label}")
        blur = 10 + (self._pulse_phase if self._pulse_phase <= 4 else 8 - self._pulse_phase) * 2
        self._shadow.setBlurRadius(blur)

    def mousePressEvent(self, event):
        if self.isEnabled() and event.button() == C.Qt.LeftButton:
            self._state = "pressed"
            self._apply_visuals()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        was_pressed = self._state == "pressed"
        super().mouseReleaseEvent(event)
        if was_pressed and self._state == "pressed":
            # Brief pressed glow if click didn't enter pending
            self._reset_timer.start(160)

    def enterEvent(self, event):
        if self.isEnabled() and self._state == "idle":
            glow = G.QColor(self.VARIANTS[self._variant]["glow"])
            glow.setAlpha(110)
            self._shadow.setColor(glow)
            self._shadow.setBlurRadius(10)
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self._state == "idle":
            self._shadow.setBlurRadius(0)
            self._shadow.setColor(G.QColor(0, 0, 0, 0))
        super().leaveEvent(event)

    def _apply_visuals(self):
        v = self.VARIANTS[self._variant]
        pad = "2px 6px" if self._compact else "3px 9px"
        font_sz = "11px" if self._compact else "11.5px"

        if not self._allowed and self._state != "pending":
            bg, border, text = "#1A2330", "#253244", "#556477"
            self.setText(self._base_label)
            self._shadow.setBlurRadius(0)
            self._shadow.setColor(G.QColor(0, 0, 0, 0))
        elif self._state == "pressed":
            bg, border, text = v["pressed"], v["glow"], "#FFFFFF"
            glow = G.QColor(v["glow"])
            glow.setAlpha(200)
            self._shadow.setColor(glow)
            self._shadow.setBlurRadius(16)
        elif self._state == "pending":
            bg, border, text = "#204266", "#38BDF8", "#E0F2FE"
            glow = G.QColor("#38BDF8")
            glow.setAlpha(180)
            self._shadow.setColor(glow)
            self._shadow.setBlurRadius(14)
        elif self._state == "success":
            bg, border, text = "#175943", "#34D399", "#D1FAE5"
            self.setText("✓" if self._compact and len(self._base_label) <= 2 else f"✓ {self._base_label}")
            glow = G.QColor("#34D399")
            glow.setAlpha(190)
            self._shadow.setColor(glow)
            self._shadow.setBlurRadius(15)
        elif self._state == "error":
            bg, border, text = "#6E2331", "#F87171", "#FEE2E2"
            self.setText("✗" if self._compact and len(self._base_label) <= 2 else f"✗ {self._base_label}")
            glow = G.QColor("#F87171")
            glow.setAlpha(190)
            self._shadow.setColor(glow)
            self._shadow.setBlurRadius(15)
        else:
            bg, border, text = v["bg"], v["border"], v["text"]
            self.setText(self._base_label)
            self._shadow.setBlurRadius(0)
            self._shadow.setColor(G.QColor(0, 0, 0, 0))

        self.setStyleSheet(
            f"QPushButton {{"
            f"  background-color: {bg};"
            f"  color: {text};"
            f"  border: 1px solid {border};"
            f"  border-radius: 7px;"
            f"  padding: {pad};"
            f"  font-size: {font_sz};"
            f"  font-weight: 600;"
            f"}}"
            f"QPushButton:hover {{ background-color: {v['hover'] if self._state == 'idle' else bg}; }}"
        )


class ActivityProgressBar(W.QWidget):
    """Smooth activity loading bar representing real LLM state:
    - idle: flat muted track
    - loading: sweeping amber/accent indeterminate bar (model loading / service starting)
    - active: filled bar proportional to real activity/context + live animated shimmer pulse
    """

    def __init__(self, accent_color: str, parent: Optional[W.QWidget] = None):
        super().__init__(parent)
        self._accent = G.QColor(accent_color)
        self._mode = "idle"  # idle | loading | active | error
        self._value = 0.0  # 0..100
        self._phase = 0.0
        self.setFixedHeight(6)
        self.setMinimumWidth(60)

        self._anim = C.QTimer(self)
        self._anim.setInterval(45)
        self._anim.timeout.connect(self._step)

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def value(self) -> float:
        return self._value

    def set_activity(self, mode: str, value: float = 0.0, tooltip: str = ""):
        mode = mode if mode in ("idle", "loading", "active", "error") else "idle"
        clamped = max(0.0, min(100.0, float(value)))
        changed = (mode != self._mode) or (abs(clamped - self._value) >= 0.5)
        self._mode = mode
        self._value = clamped
        if tooltip:
            self.setToolTip(tooltip)
        if mode in ("loading", "active"):
            if not self._anim.isActive():
                if self._phase == 0.0:
                    self._phase = 0.30
                self._anim.start()
        else:
            if self._anim.isActive():
                self._anim.stop()
            self._phase = 0.0
        if changed:
            self.update()

    def _step(self):
        self._phase = (self._phase + 0.035) % 1.0
        self.update()

    def paintEvent(self, event):
        painter = G.QPainter(self)
        painter.setRenderHint(G.QPainter.Antialiasing)
        rect = C.QRectF(self.rect())
        radius = rect.height() / 2.0

        # Background track
        painter.setPen(C.Qt.NoPen)
        painter.setBrush(G.QColor("#273546"))
        painter.drawRoundedRect(rect, radius, radius)

        w = rect.width()
        if self._mode == "error":
            painter.setBrush(G.QColor("#993344"))
            painter.drawRoundedRect(C.QRectF(0, 0, w, rect.height()), radius, radius)
        elif self._mode == "loading":
            # Sweeping indeterminate pulse in amber/accent blend
            bar_w = max(28.0, w * 0.34)
            pos = self._phase * (w + bar_w) - bar_w
            grad = G.QLinearGradient(pos, 0, pos + bar_w, 0)
            c0 = G.QColor("#F59E0B")
            c0.setAlpha(40)
            c1 = G.QColor("#FBBF24")
            c1.setAlpha(240)
            c2 = G.QColor(self._accent)
            c2.setAlpha(220)
            grad.setColorAt(0.0, c0)
            grad.setColorAt(0.5, c1)
            grad.setColorAt(1.0, c2)
            painter.setClipRect(rect)
            painter.setBrush(grad)
            painter.drawRoundedRect(C.QRectF(pos, 0, bar_w, rect.height()), radius, radius)
        elif self._mode == "active":
            if self._value >= 5.0:
                fill_w = max(12.0, w * (self._value / 100.0))
                painter.setBrush(self._accent)
                painter.drawRoundedRect(C.QRectF(0, 0, fill_w, rect.height()), radius, radius)
                # Animated shimmer moving across active fill
                shimmer_w = max(18.0, fill_w * 0.35)
                pos = self._phase * (fill_w + shimmer_w) - shimmer_w
                grad = G.QLinearGradient(pos, 0, pos + shimmer_w, 0)
                grad.setColorAt(0.0, G.QColor(255, 255, 255, 0))
                grad.setColorAt(0.5, G.QColor(255, 255, 255, 115))
                grad.setColorAt(1.0, G.QColor(255, 255, 255, 0))
                painter.setClipRect(C.QRectF(0, 0, fill_w, rect.height()))
                painter.setBrush(grad)
                painter.drawRoundedRect(C.QRectF(pos, 0, shimmer_w, rect.height()), radius, radius)
            else:
                # Active request without % metric (e.g. cloud inference in flight)
                bar_w = max(36.0, w * 0.40)
                pos = self._phase * (w + bar_w) - bar_w
                grad = G.QLinearGradient(pos, 0, pos + bar_w, 0)
                c_edge = G.QColor(self._accent)
                c_edge.setAlpha(35)
                c_mid = G.QColor(self._accent)
                c_mid.setAlpha(245)
                grad.setColorAt(0.0, c_edge)
                grad.setColorAt(0.5, c_mid)
                grad.setColorAt(1.0, c_edge)
                painter.setClipRect(rect)
                painter.setBrush(grad)
                painter.drawRoundedRect(C.QRectF(pos, 0, bar_w, rect.height()), radius, radius)
        elif self._value > 0.0:
            # Idle but showing subtle static context/quota indicator if explicitly supplied
            fill_w = max(4.0, w * (self._value / 100.0))
            muted = G.QColor(self._accent)
            muted.setAlpha(95)
            painter.setBrush(muted)
            painter.drawRoundedRect(C.QRectF(0, 0, fill_w, rect.height()), radius, radius)

        painter.end()


class BaseLLMCard(W.QFrame):
    """Base expandable status card with dot, status badge, quick actions, activity bar, and details."""

    _feedback_signal = C.Signal(str, bool)
    height_changed = C.Signal()

    def __init__(self, key: str, title: str, color: str, subtitle: str, parent=None):
        super().__init__(parent)
        self.key = key
        self.color = color
        self.setObjectName("llmCard")
        self.setFrameShape(W.QFrame.NoFrame)

        self._fb_timer = C.QTimer(self)
        self._fb_timer.setSingleShot(True)
        self._fb_timer.timeout.connect(self._clear_feedback)
        self._feedback_signal.connect(self._on_feedback_signal)

        self._root = W.QVBoxLayout(self)
        self._root.setContentsMargins(10, 8, 10, 8)
        self._root.setSpacing(5)

        # Row 1: Dot, Title, Status badge, Quick buttons, Expand arrow
        self.header = W.QHBoxLayout()
        self.header.setContentsMargins(0, 0, 0, 0)
        self.header.setSpacing(6)

        self.dot = W.QLabel()
        self.dot.setFixedSize(11, 11)
        self.dot.setStyleSheet(f"background-color: {color}; border-radius: 5px;")
        self.header.addWidget(self.dot)

        self.title_lbl = W.QLabel(title)
        self.title_lbl.setStyleSheet("font-size: 13px; font-weight: 600; color: #F1F5F9;")
        self.header.addWidget(self.title_lbl)

        self.badge = W.QLabel("Checking")
        self.badge.setStyleSheet(self._badge_css("#334155", "#CBD5E1"))
        self.header.addWidget(self.badge)

        self.header.addStretch(1)

        self.quick_box = W.QHBoxLayout()
        self.quick_box.setContentsMargins(0, 0, 0, 0)
        self.quick_box.setSpacing(4)
        self.header.addLayout(self.quick_box)

        self.toggle_btn = FeedbackButton("▶", "Expand or collapse details", variant="neutral", compact=True)
        self.toggle_btn.setFixedWidth(24)
        self.toggle_btn.clicked.connect(self.toggle_details)
        self.header.addWidget(self.toggle_btn)

        self._root.addLayout(self.header)

        # Row 2: Subtitle (model / IP / limit summary) + right-side activity text
        meta_row = W.QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)
        self.subtitle_lbl = W.QLabel(subtitle)
        self.subtitle_lbl.setObjectName("secondary")
        self.subtitle_lbl.setWordWrap(True)
        meta_row.addWidget(self.subtitle_lbl, 1)

        self.activity_lbl = W.QLabel("Idle")
        self.activity_lbl.setObjectName("secondary")
        self.activity_lbl.setAlignment(C.Qt.AlignRight | C.Qt.AlignVCenter)
        meta_row.addWidget(self.activity_lbl)
        self._root.addLayout(meta_row)

        # Row 3: Live activity bar
        self.activity_bar = ActivityProgressBar(color, self)
        self._root.addWidget(self.activity_bar)

        # Optional inline feedback line (shown briefly on error/status)
        self.feedback_lbl = W.QLabel("")
        self.feedback_lbl.setObjectName("cardFeedback")
        self.feedback_lbl.setWordWrap(True)
        self.feedback_lbl.hide()
        self._root.addWidget(self.feedback_lbl)

        # Expandable detail panel
        self.detail_frame = W.QFrame()
        self.detail_frame.setObjectName("detailPanel")
        self.detail_frame.setVisible(False)
        self.detail_layout = W.QVBoxLayout(self.detail_frame)
        self.detail_layout.setContentsMargins(8, 7, 8, 7)
        self.detail_layout.setSpacing(4)
        self._root.addWidget(self.detail_frame)

    @staticmethod
    def _badge_css(bg: str, fg: str) -> str:
        return (
            f"background-color: {bg}; color: {fg}; border-radius: 7px;"
            f"padding: 1px 7px; font-size: 10px; font-weight: 600;"
        )

    def set_badge(self, text: str, tone: str = "muted"):
        tones = {
            "ok": ("#154437", "#6EE7B7"),
            "active": ("#163F66", "#7DD3FC"),
            "warn": ("#4D3816", "#FCD34D"),
            "err": ("#591D29", "#FCA5A5"),
            "muted": ("#273445", "#94A3B8"),
        }
        bg, fg = tones.get(tone, tones["muted"])
        self.badge.setText(text)
        self.badge.setStyleSheet(self._badge_css(bg, fg))

    def _clear_feedback(self):
        was_visible = self.feedback_lbl.isVisible()
        self.feedback_lbl.hide()
        if was_visible:
            self.height_changed.emit()

    def _on_feedback_signal(self, message: str, is_error: bool):
        self.show_feedback(message, is_error=is_error, auto_hide_ms=4200 if is_error else 2600)

    def show_feedback(self, message: str, is_error: bool = False, auto_hide_ms: int = 0):
        self._fb_timer.stop()
        was_visible = self.feedback_lbl.isVisible()
        if not message:
            self.feedback_lbl.hide()
            if was_visible:
                self.height_changed.emit()
            return
        color = "#FCA5A5" if is_error else "#6EE7B7"
        self.feedback_lbl.setStyleSheet(f"color: {color}; font-size: 10.5px;")
        self.feedback_lbl.setText(message[:180])
        self.feedback_lbl.show()
        if not was_visible:
            self.height_changed.emit()
        if auto_hide_ms > 0:
            self._fb_timer.start(auto_hide_ms)

    def toggle_details(self):
        visible = not self.detail_frame.isVisible()
        self.detail_frame.setVisible(visible)
        self.toggle_btn._base_label = "▼" if visible else "▶"
        self.toggle_btn._apply_visuals()
        self.height_changed.emit()

    def _add_detail_label(self, text: str) -> W.QLabel:
        lbl = W.QLabel(text)
        lbl.setObjectName("detailText")
        lbl.setWordWrap(True)
        self.detail_layout.addWidget(lbl)
        return lbl

    def _run_action(self, btn: FeedbackButton, controller, action: str, model: Optional[str] = None, label: str = ""):
        btn.begin_pending(label or f"Running {action}…")
        self.show_feedback(f"{label or action.title()}…", is_error=False)

        def on_done(ok: bool, msg: str):
            btn.complete_from_thread(ok, msg)
            self._feedback_signal.emit(msg, not ok)

        started = controller.operation(self.key, action, model=model, on_done=on_done)
        if not started:
            btn.complete_from_thread(False, "Cancelled or operation already in progress")
            self.show_feedback("Operation cancelled or busy", is_error=True, auto_hide_ms=3000)


class OpenAIStatusCard(BaseLLMCard):
    """OpenAI GPT card: chosen OpenCode account, usage limits, available limits, and live activity."""

    def __init__(self, controller, parent=None):
        super().__init__(
            "openai", "OpenAI GPT", CARD_COLORS["openai"], "OpenCode Account: checking…", parent
        )
        self.controller = controller
        self.refresh_btn = FeedbackButton("↻", "Refresh OpenAI account & usage limits", "neutral", compact=True)
        self.refresh_btn.clicked.connect(lambda: self._run_action(self.refresh_btn, controller, "refresh", label="Refreshing OpenAI"))
        self.quick_box.addWidget(self.refresh_btn)

        # Focused strictly on chosen OpenCode account + usage limits & available limits
        self.account_lbl = self._add_detail_label("OpenCode Account: checking…")
        self.avail_lbl = self._add_detail_label("Availability: checking…")
        self.limit_5h_lbl = self._add_detail_label("5h Limit — Used: — · Available: —")
        self.limit_wk_lbl = self._add_detail_label("Weekly Limit — Used: — · Available: —")
        self.limit_note_lbl = self._add_detail_label("")
        self.limit_note_lbl.setStyleSheet("color: #FCD34D; font-size: 10.5px;")
        self.limit_note_lbl.hide()

        btn_row = W.QHBoxLayout()
        btn_row.setSpacing(6)
        self.detail_refresh_btn = FeedbackButton("Refresh Limits", "Poll chosen OpenCode account & usage limits", "neutral")
        self.detail_refresh_btn.clicked.connect(lambda: self._run_action(self.detail_refresh_btn, controller, "refresh", label="Refreshing OpenAI"))
        btn_row.addWidget(self.detail_refresh_btn)
        btn_row.addStretch(1)
        self.detail_layout.addLayout(btn_row)

    def update_from_snapshot(self, ep: dict, active_count: int = 0, sample: Optional[dict] = None):
        usage = ep.get("usage") or {}
        h5 = usage.get("5h")
        wk = usage.get("week")
        h5_used = usage.get("5h_used")
        wk_used = usage.get("week_used")
        avail = ep.get("available")
        connected = ep.get("connected")
        pstate = str(ep.get("provider_state", "unknown")).upper()
        pending = ep.get("pending")
        is_active = bool(ep.get("active")) or active_count > 0

        acct_label = ep.get("active_account")
        acct_email = ep.get("active_account_email")
        registered = ep.get("registered_accounts") or []
        mismatch = bool(ep.get("usage_account_mismatch"))
        usage_email = ep.get("usage_account_email")

        chosen_display = (
            f"{acct_label} ({acct_email})" if (acct_label and acct_email)
            else (acct_label or "Not configured")
        )

        # Badge
        if pending:
            self.set_badge("Refreshing", "warn")
        elif is_active:
            self.set_badge("Active", "active")
        elif avail is True:
            self.set_badge("Available", "ok")
        elif pstate in ("COOLDOWN", "RATE_LIMITED"):
            self.set_badge(pstate.title(), "warn")
        elif connected is False:
            self.set_badge("Offline", "err")
        elif avail is False:
            self.set_badge("Unavailable", "warn")
        else:
            self.set_badge("Checking", "muted")

        # Compact summary: Chosen OpenCode account + 5h/Weekly usage & available limits
        limit_parts = []
        if isinstance(h5, (list, tuple)) and len(h5) >= 1:
            used5 = h5_used if isinstance(h5_used, (int, float)) else (100 - h5[0])
            limit_parts.append(f"5h {used5:.0f}% used / {h5[0]:.0f}% avail")
        if isinstance(wk, (list, tuple)) and len(wk) >= 1:
            usedw = wk_used if isinstance(wk_used, (int, float)) else (100 - wk[0])
            limit_parts.append(f"Wk {usedw:.0f}% used / {wk[0]:.0f}% avail")
        if limit_parts:
            limit_summary = " · ".join(limit_parts)
        else:
            limit_summary = "Limits: unavailable"
        self.subtitle_lbl.setText(f"Account: {chosen_display} · {limit_summary}")

        # Activity bar
        eng = sample.get("engagement") if sample else None
        rate = ep.get("rate") or (sample.get("rate") if sample else None)
        if pending:
            self.activity_bar.set_activity("loading", 0, pending)
            self.activity_lbl.setText("Checking…")
        elif is_active:
            pct = float(eng) if isinstance(eng, (int, float)) and eng > 0 else 0.0
            self.activity_bar.set_activity("active", pct, f"OpenAI active · {active_count or 1} req")
            self.activity_lbl.setText(f"{rate:.1f} tok/s" if rate else "Generating")
        else:
            self.activity_bar.set_activity("idle", 0.0, "OpenAI idle")
            self.activity_lbl.setText("Available" if avail else "Idle")

        # Expanded details (only chosen account, availability, usage & available limits)
        if len(registered) > 1:
            self.account_lbl.setText(f"Chosen OpenCode Account: {chosen_display}  [{', '.join(registered)}]")
        else:
            self.account_lbl.setText(f"Chosen OpenCode Account: {chosen_display}")

        self.avail_lbl.setText(f"Availability: {'Available' if avail else 'Unavailable'}")

        if isinstance(h5, (list, tuple)) and len(h5) >= 2:
            used5 = h5_used if isinstance(h5_used, (int, float)) else (100 - h5[0])
            rst = _fmt_reset(h5[1])
            self.limit_5h_lbl.setText(
                f"5h Limit — Used: {used5:.0f}% · Available: {h5[0]:.0f}%" + (f" (resets {rst})" if rst else "")
            )
        else:
            self.limit_5h_lbl.setText("5h Limit — Used: — · Available: unavailable")

        if isinstance(wk, (list, tuple)) and len(wk) >= 2:
            usedw = wk_used if isinstance(wk_used, (int, float)) else (100 - wk[0])
            rst = _fmt_reset(wk[1])
            self.limit_wk_lbl.setText(
                f"Weekly Limit — Used: {usedw:.0f}% · Available: {wk[0]:.0f}%" + (f" (resets {rst})" if rst else "")
            )
        else:
            self.limit_wk_lbl.setText("Weekly Limit — Used: — · Available: unavailable")

        if mismatch and usage_email:
            self.limit_note_lbl.setText(
                f"Note: Codex limits are currently linked to {usage_email} (OpenCode active: {acct_email})."
            )
            self.limit_note_lbl.show()
        else:
            self.limit_note_lbl.hide()


class NemotronStatusCard(BaseLLMCard):
    """NVIDIA Nemotron card: availability, connectivity, latency, tok/s, and parameters."""

    def __init__(self, controller, parent=None):
        super().__init__(
            "nvidia", "NVIDIA Nemotron", CARD_COLORS["nvidia"], "Supervisor · nemotron-3-ultra-550b-a55b", parent
        )
        self.controller = controller
        self.refresh_btn = FeedbackButton("↻", "Refresh NVIDIA Nemotron connectivity & status", "neutral", compact=True)
        self.refresh_btn.clicked.connect(lambda: self._run_action(self.refresh_btn, controller, "refresh", label="Refreshing Nemotron"))
        self.quick_box.addWidget(self.refresh_btn)

        self.avail_lbl = self._add_detail_label("Availability: checking…")
        self.conn_lbl = self._add_detail_label("Connectivity: checking…")
        self.auth_lbl = self._add_detail_label("Auth: checking…")
        self.perf_lbl = self._add_detail_label("Speed: — tok/s · Latency: — ms")
        self.role_lbl = self._add_detail_label("Supervisor Role: Active Supervisor · State: READY")
        self.counts_lbl = self._add_detail_label("Requests: 0 · Tokens: 0 · Rate Limit Events: 0")
        self.recovery_lbl = self._add_detail_label("Cooldown: — · Recovery Probes: 0/2 · Failovers: 0")
        self.fail_lbl = self._add_detail_label("Last Failure: —")

        btn_row = W.QHBoxLayout()
        btn_row.setSpacing(6)
        self.detail_refresh_btn = FeedbackButton("Refresh Status", "Probe NVIDIA API connectivity & auth", "neutral")
        self.detail_refresh_btn.clicked.connect(lambda: self._run_action(self.detail_refresh_btn, controller, "refresh", label="Refreshing Nemotron"))
        self.diag_btn = FeedbackButton("Diagnostics", "Run NVIDIA provider diagnostics", "neutral")
        self.diag_btn.clicked.connect(lambda: self._run_action(self.diag_btn, controller, "diagnostics", label="Nemotron diagnostics"))
        btn_row.addWidget(self.detail_refresh_btn)
        btn_row.addWidget(self.diag_btn)
        btn_row.addStretch(1)
        self.detail_layout.addLayout(btn_row)

    def update_from_snapshot(self, ep: dict, active_count: int = 0, sample: Optional[dict] = None):
        model = str(ep.get("model", "nvidia/nvidia/nemotron-3-ultra-550b-a55b")).split("/")[-1]
        avail = ep.get("available")
        connected = ep.get("connected")
        connectivity = ep.get("connectivity", "checking…")
        lat = ep.get("latency_ms")
        pstate = str(ep.get("provider_state", "unknown")).upper()
        designation = ep.get("designation", "Active Supervisor")
        pending = ep.get("pending")
        rate = ep.get("rate") or (sample.get("rate") if sample else None)
        is_active = bool(ep.get("active")) or active_count > 0

        if pending:
            self.set_badge("Checking", "warn")
        elif is_active:
            self.set_badge("Active", "active")
        elif avail is True:
            self.set_badge("Connected", "ok")
        elif pstate in ("COOLDOWN", "RATE_LIMITED"):
            self.set_badge(pstate.title(), "warn")
        elif connected is True:
            self.set_badge("Reachable", "warn")
        elif connected is False:
            self.set_badge("Offline", "err")
        else:
            self.set_badge("Checking", "muted")

        lat_str = f"{lat:.0f} ms" if isinstance(lat, (int, float)) else "—"
        rate_str = f"{rate:.1f} tok/s" if isinstance(rate, (int, float)) else "— tok/s"
        self.subtitle_lbl.setText(f"{model} · {connectivity} · {lat_str}")

        eng = sample.get("engagement") if sample else None
        if pending:
            self.activity_bar.set_activity("loading", 0, pending)
            self.activity_lbl.setText("Probing…")
        elif is_active:
            pct = float(eng) if isinstance(eng, (int, float)) and eng > 0 else 0.0
            self.activity_bar.set_activity("active", pct, f"Nemotron active · {rate_str}")
            self.activity_lbl.setText(rate_str if rate else "Generating")
        elif connected is False:
            self.activity_bar.set_activity("error", 0, f"NVIDIA API unreachable: {connectivity}")
            self.activity_lbl.setText("Offline")
        else:
            self.activity_bar.set_activity("idle", 0.0, "NVIDIA Nemotron idle")
            self.activity_lbl.setText(designation)

        self.avail_lbl.setText(f"Availability: {'Available' if avail else 'Unavailable'} · Endpoint: {ep.get('url') or 'https://integrate.api.nvidia.com/v1'}")
        self.conn_lbl.setText(f"Connectivity: {connectivity} · RTT Latency: {_fmt_num(lat, ' ms')}")
        self.auth_lbl.setText(f"Auth: {ep.get('auth', 'checking…')}")
        self.perf_lbl.setText(f"Speed: {rate_str} · Context: {_fmt_num(ep.get('context'))} / {_fmt_num(ep.get('capacity'))}")
        self.role_lbl.setText(f"Supervisor Role: {designation} · State: {pstate}")
        self.counts_lbl.setText(
            f"Requests: {ep.get('total_requests', 0)} · Tokens: {ep.get('total_tokens', 0)} · "
            f"Rate Limit Events: {ep.get('rate_limit_events', 0)}"
        )
        cd = ep.get("cooldown_remaining", 0) or 0
        cd_txt = f"{int(cd // 60)}m {int(cd % 60)}s" if cd > 0 else "—"
        self.recovery_lbl.setText(
            f"Cooldown: {cd_txt} · Recovery Probes: {ep.get('recovery_probes_passed', 0)}/2 · "
            f"Failovers: {ep.get('failover_events', 0)}"
        )
        self.fail_lbl.setText(f"Last Failure: {ep.get('last_failure_reason') or '—'}")


class LocalLLMStatusCard(BaseLLMCard):
    """Local LLM endpoint card (ASUS Ollama or Lenovo Colibri) with enable checkbox,
    IP, Start/Stop buttons, model loading into memory, live activity bar, and hardware telemetry."""

    def __init__(self, controller, key: str, title: str, default_subtitle: str, is_ollama: bool = False, parent=None):
        super().__init__(key, title, CARD_COLORS.get(key, "#22B994"), default_subtitle, parent)
        self.controller = controller
        self.is_ollama = is_ollama

        # Checkbox to include/exclude this local LLM from fleet dispatch
        self.use_checkbox = W.QCheckBox()
        self.use_checkbox.setObjectName("slotCheck")
        self.use_checkbox.setChecked(controller.is_slot_enabled(key) if hasattr(controller, "is_slot_enabled") else True)
        self.use_checkbox.setCursor(C.Qt.PointingHandCursor)
        self.use_checkbox.setToolTip(f"Use {title} in fleet dispatch (uncheck to exclude)")
        self.use_checkbox.toggled.connect(self._on_use_toggled)
        self.header.insertWidget(0, self.use_checkbox)

        # Inline Start & Stop buttons right on the card header!
        start_tip = "Start Ollama & load selected model into memory" if is_ollama else f"Start {title} Colibri service & load model into memory"
        stop_tip = "Stop Ollama LLM service" if is_ollama else f"Stop {title} Colibri LLM service"

        self.start_btn = FeedbackButton("Start", start_tip, variant="start", compact=True)
        self.stop_btn = FeedbackButton("Stop", stop_tip, variant="stop", compact=True)
        self.start_btn.clicked.connect(self._on_start_clicked)
        self.stop_btn.clicked.connect(self._on_stop_clicked)

        self.quick_box.addWidget(self.start_btn)
        self.quick_box.addWidget(self.stop_btn)

        # For ASUS Ollama: compact model selector row so user picks which model Start loads
        self.model_combo: Optional[W.QComboBox] = None
        if is_ollama:
            model_row = W.QHBoxLayout()
            model_row.setContentsMargins(0, 0, 0, 0)
            model_row.setSpacing(6)
            lbl = W.QLabel("Model:")
            lbl.setObjectName("secondary")
            model_row.addWidget(lbl)
            self.model_combo = W.QComboBox()
            self.model_combo.addItems(["gpt-oss:20b", "gemma4:12b", "devstral-small-2:24b"])
            self.model_combo.setFixedHeight(24)
            model_row.addWidget(self.model_combo, 1)
            self.unload_btn = FeedbackButton("Unload", "Unload model from VRAM (keep Ollama running)", "neutral", compact=True)
            self.unload_btn.clicked.connect(self._on_unload_clicked)
            model_row.addWidget(self.unload_btn)
            # Insert right above the activity bar
            self._root.insertLayout(2, model_row)
        else:
            self.unload_btn = None

        # Expanded detail telemetry
        self.endpoint_lbl = self._add_detail_label("Endpoint: —")
        self.service_lbl = self._add_detail_label("Service: checking…")
        self.model_lbl = self._add_detail_label("Model: —")
        self.perf_lbl = self._add_detail_label("Speed: — tok/s · Context: — / —")
        self.hw_lbl = self._add_detail_label("CPU: —% · GPU: —% · VRAM: — · RAM: —")
        self.ssh_lbl = self._add_detail_label("Management: checking…")
        self.last_ok_lbl = self._add_detail_label("Last OK: never · Error: —")

        # Secondary action buttons inside expanded panel
        extra = W.QHBoxLayout()
        extra.setSpacing(5)
        self.restart_btn = FeedbackButton("Restart", f"Restart {title} LLM service", "neutral", compact=True)
        self.restart_btn.clicked.connect(lambda: self._run_action(self.restart_btn, controller, "restart", label=f"Restarting {title}"))
        self.probe_btn = FeedbackButton("Probe", f"Run short inference probe on {title}", "neutral", compact=True)
        self.probe_btn.clicked.connect(self._on_probe_clicked)
        self.refresh_btn = FeedbackButton("Refresh", f"Refresh {title} telemetry", "neutral", compact=True)
        self.refresh_btn.clicked.connect(lambda: self._run_action(self.refresh_btn, controller, "refresh", label=f"Refreshing {title}"))
        self.diag_btn = FeedbackButton("Diagnostics", f"Collect {title} service diagnostics", "neutral", compact=True)
        self.diag_btn.clicked.connect(lambda: self._run_action(self.diag_btn, controller, "diagnostics", label=f"{title} diagnostics"))
        for b in (self.restart_btn, self.probe_btn, self.refresh_btn, self.diag_btn):
            extra.addWidget(b)
        extra.addStretch(1)
        self.detail_layout.addLayout(extra)

    def _selected_model(self) -> Optional[str]:
        return self.model_combo.currentText() if self.model_combo else None

    def _on_use_toggled(self, checked: bool):
        if hasattr(self.controller, "set_slot_enabled"):
            self.controller.set_slot_enabled(self.key, checked)
        self._apply_enabled_visual(checked)
        self.show_feedback(
            "Enabled for fleet dispatch" if checked else "Excluded from fleet dispatch",
            is_error=False,
            auto_hide_ms=2000,
        )

    def _apply_enabled_visual(self, enabled: bool):
        if enabled:
            self.title_lbl.setStyleSheet("font-size: 13px; font-weight: 600; color: #F1F5F9;")
            self.dot.setStyleSheet(f"background-color: {self.color}; border-radius: 5px;")
        else:
            self.title_lbl.setStyleSheet("font-size: 13px; font-weight: 600; color: #64748B;")
            self.dot.setStyleSheet("background-color: #475569; border-radius: 5px;")

    def _on_start_clicked(self):
        if self.is_ollama:
            model = self._selected_model()
            self._run_action(self.start_btn, self.controller, "start_load", model=model, label=f"Loading {model}")
        else:
            self._run_action(self.start_btn, self.controller, "start", label="Starting & loading model")

    def _on_stop_clicked(self):
        self._run_action(self.stop_btn, self.controller, "stop", label="Stopping LLM service")

    def _on_unload_clicked(self):
        model = self._selected_model()
        self._run_action(self.unload_btn, self.controller, "unload", model=model, label=f"Unloading {model}")

    def _on_probe_clicked(self):
        model = self._selected_model() if self.is_ollama else None
        self._run_action(self.probe_btn, self.controller, "probe", model=model, label="Probing inference")

    def update_from_snapshot(self, ep: dict, active_count: int = 0, sample: Optional[dict] = None):
        state_text = lifecycle(ep, tracked=active_count > 0)
        connected = bool(ep.get("connected"))
        ready = bool(ep.get("inference_ready"))
        pending = ep.get("pending")
        is_active = bool(ep.get("active")) or active_count > 0
        rate = ep.get("rate") if ep.get("rate") is not None else (sample.get("rate") if sample else None)

        # Badge
        slot_enabled = self.use_checkbox.isChecked()
        self._apply_enabled_visual(slot_enabled)
        if not slot_enabled:
            self.set_badge("Excluded", "muted")
        elif pending:
            self.set_badge(pending[:18], "warn")
        elif is_active:
            self.set_badge("Generating", "active")
        elif ready:
            self.set_badge("Ready", "ok")
        elif connected:
            self.set_badge("No Model" if self.is_ollama else "Loading", "warn")
        elif ep.get("unit_state") == "inactive":
            self.set_badge("Stopped", "muted")
        elif ep.get("service") == "checking":
            self.set_badge("Checking", "muted")
        else:
            self.set_badge("Offline", "err")

        # Summary line: Name / Model / Backend / IP:Port
        host_port = ep.get("host_port") or (ep.get("url", "").replace("http://", "").replace("https://", "")) or "—"
        model_name = ep.get("model") or "none loaded"
        backend = ep.get("backend") or ("Ollama" if self.is_ollama else "Colibri")
        self.subtitle_lbl.setText(f"{model_name} · {backend} · {host_port}")

        # Update ASUS installed model list without losing current selection
        if self.model_combo is not None:
            installed = ep.get("installed") or []
            if installed:
                existing = [self.model_combo.itemText(i) for i in range(self.model_combo.count())]
                if installed != existing:
                    cur = self.model_combo.currentText()
                    self.model_combo.clear()
                    self.model_combo.addItems(installed)
                    if cur in installed:
                        self.model_combo.setCurrentText(cur)

        # Activity loading bar
        eng = sample.get("engagement") if sample else None
        ctx = ep.get("context")
        cap = ep.get("capacity")
        ctx_pct = (100.0 * ctx / cap) if (ctx is not None and cap) else None

        if pending or "loading" in state_text.lower() or "starting" in state_text.lower() or "stopping" in state_text.lower():
            self.activity_bar.set_activity("loading", 0.0, state_text)
            self.activity_lbl.setText(pending or state_text)
        elif is_active:
            pct = float(eng) if isinstance(eng, (int, float)) and eng > 0 else (ctx_pct or 0.0)
            tip = f"Generating · {_fmt_num(rate, ' tok/s')} · ctx {_fmt_num(ctx)}/{_fmt_num(cap)}"
            self.activity_bar.set_activity("active", pct, tip)
            self.activity_lbl.setText(f"{rate:.1f} tok/s" if isinstance(rate, (int, float)) else "Generating")
        elif not connected and ep.get("service") not in ("checking", None) and ep.get("unit_state") != "inactive":
            self.activity_bar.set_activity("error", 0.0, state_text)
            self.activity_lbl.setText("Offline")
        else:
            # Show subtle loaded/context level when ready, else 0
            idle_fill = min(100.0, ctx_pct) if (ready and ctx_pct) else (10.0 if ready else 0.0)
            self.activity_bar.set_activity("idle", idle_fill, state_text)
            self.activity_lbl.setText("Ready" if ready else state_text.split("·")[0].strip())

        # Enable/disable buttons strictly from backend capability & connection
        mgmt = bool(ep.get("management"))
        designated = bool(ep.get("managed_service"))
        reason = ep.get("management_detail", "Management not verified")
        installed_ok = bool(ep.get("installed"))

        unit_running = connected or ep.get("unit_state") in ("active", "activating")
        if self.is_ollama:
            self.start_btn.set_allowed(connected or mgmt, reason)
            self.stop_btn.set_allowed(
                mgmt and designated and unit_running,
                "Service already stopped" if not unit_running else reason,
            )
            if self.unload_btn is not None:
                has_loaded = bool(ep.get("loaded"))
                self.unload_btn.set_allowed(connected and has_loaded, "No model loaded" if not has_loaded else reason)
        else:
            self.start_btn.set_allowed(mgmt and not connected, "Service already running" if connected else reason)
            self.stop_btn.set_allowed(
                mgmt and designated and unit_running,
                "Service already stopped" if not unit_running else reason,
            )

        self.restart_btn.set_allowed(mgmt and designated, reason)
        self.probe_btn.set_allowed(connected and (installed_ok if self.is_ollama else ready), "Endpoint not ready")

        # Expanded details
        self.endpoint_lbl.setText(f"Endpoint: {ep.get('url') or host_port} ({host_port})")
        unit_st = ep.get("unit_state") or "unknown"
        self.service_lbl.setText(f"Status: {state_text} · Unit: {unit_st} · API: {ep.get('api_auth', 'unknown')}")
        self.model_lbl.setText(f"Model: {model_name} · Backend: {backend}")
        self.perf_lbl.setText(
            f"Speed: {_fmt_num(rate, ' tok/s')} · Context: {_fmt_num(ctx)} / {_fmt_num(cap)}"
        )

        # Hardware formatting (safe against 0.0!)
        cpu_str = _fmt_num(ep.get("cpu"), "%")
        gpu_str = _fmt_num(ep.get("gpu"), "%")
        if ep.get("vram_used_mib") is not None and ep.get("vram_total_mib") is not None:
            vram_str = f"{ep['vram_used_mib']/1024:.2f}/{ep['vram_total_mib']/1024:.2f} GB"
        elif ep.get("vram_used_gb") is not None and ep.get("vram_total_gb") is not None:
            vram_str = f"{ep['vram_used_gb']:.2f}/{ep['vram_total_gb']:.2f} GB"
        elif ep.get("vram_used_gb") is not None:
            vram_str = f"{ep['vram_used_gb']:.2f} GB"
        else:
            vram_str = "—"
        if ep.get("ram_used") is not None and ep.get("ram_total") is not None:
            ram_str = f"{ep['ram_used']/1024**3:.1f}/{ep['ram_total']/1024**3:.1f} GB"
        else:
            ram_str = "—"
        self.hw_lbl.setText(f"CPU: {cpu_str} · GPU: {gpu_str} · VRAM: {vram_str} · RAM: {ram_str}")

        if self.is_ollama:
            self.ssh_lbl.setText(f"Service Control: {'Verified (systemctl)' if mgmt else reason}")
        else:
            self.ssh_lbl.setText(f"SSH: {ep.get('ssh_auth', 'checking…')} · {ep.get('overlay', 'checking…')}")

        last_ok = ep.get("last_success")
        ok_txt = time.strftime("%H:%M:%S", time.localtime(last_ok)) if last_ok else "never"
        err_txt = ep.get("error") or "—"
        self.last_ok_lbl.setText(f"Last OK: {ok_txt} · Error: {err_txt}")


class _DragHeader(W.QWidget):
    def mousePressEvent(self, event):
        if event.button() == C.Qt.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemMove()


class FloatingStatusWindow(W.QWidget):
    """Standalone frameless floating portrait widget (non-resizable, auto-fit height, collapsible)."""

    FIXED_WIDTH = 460
    COLLAPSED_HEIGHT = 42

    def __init__(self, controller, layout_path: Path):
        super().__init__(None, C.Qt.Window | C.Qt.FramelessWindowHint)
        self.controller = controller
        self.layout_path = Path(layout_path)
        self.collapsed = False
        self.pinned = False
        self.wayland = W.QApplication.platformName().startswith("wayland")

        self.setAttribute(C.Qt.WA_TranslucentBackground)
        self.setWindowTitle("LLM Status")
        self.setFixedWidth(self.FIXED_WIDTH)
        self.setStyleSheet(STATUS_STYLE)

        self._save_timer = C.QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self.save_layout)

        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.surface = W.QFrame()
        self.surface.setObjectName("surface")
        outer.addWidget(self.surface)

        self._surface_layout = W.QVBoxLayout(self.surface)
        self._surface_layout.setContentsMargins(11, 9, 11, 10)
        self._surface_layout.setSpacing(8)

        # Header
        self.header = _DragHeader()
        hline = W.QHBoxLayout(self.header)
        hline.setContentsMargins(0, 0, 0, 0)
        hline.setSpacing(6)

        self.title_lbl = W.QLabel("LLM Control Center · Status")
        self.title_lbl.setAttribute(C.Qt.WA_TransparentForMouseEvents)
        self.title_lbl.setStyleSheet("font-size: 15px; font-weight: 600; color: #F8FAFC;")
        hline.addWidget(self.title_lbl, 1)

        self.refresh_all_btn = FeedbackButton("↻", "Refresh all 6 LLM endpoints", "neutral", compact=True)
        self.refresh_all_btn.clicked.connect(self._refresh_all)
        hline.addWidget(self.refresh_all_btn)

        self.pin_btn = FeedbackButton("⌖", "Toggle always on top", "neutral", compact=True)
        self.pin_btn.clicked.connect(self.toggle_pin)
        hline.addWidget(self.pin_btn)

        self.collapse_btn = FeedbackButton("−", "Collapse or expand widget", "neutral", compact=True)
        self.collapse_btn.clicked.connect(self.toggle_collapse)
        hline.addWidget(self.collapse_btn)

        self._surface_layout.addWidget(self.header)

        # Body container (hidden when collapsed)
        self.body = W.QWidget()
        self._body_layout = W.QVBoxLayout(self.body)
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(8)
        self._surface_layout.addWidget(self.body, 1)

        # Cloud Supervisor Mode selector
        self.sup_widget = W.QWidget()
        sup_row = W.QHBoxLayout(self.sup_widget)
        sup_row.setContentsMargins(0, 0, 0, 0)
        sup_row.setSpacing(8)
        sup_lbl = W.QLabel("Cloud Supervisor:")
        sup_lbl.setStyleSheet("color: #CBD5E1; font-size: 12px;")
        sup_row.addWidget(sup_lbl)
        self.supervisor_combo = W.QComboBox()
        self.supervisor_combo.addItems(["AUTO (NVIDIA → OpenAI)", "NVIDIA Only", "OpenAI Only"])
        self._sync_supervisor_combo()
        self.supervisor_combo.currentIndexChanged.connect(self._on_supervisor_changed)
        sup_row.addWidget(self.supervisor_combo, 1)
        self._body_layout.addWidget(self.sup_widget)

        # Scroll area with all 6 LLM cards (auto-fits content; only scrolls if exceeding screen height)
        self.scroll = W.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(W.QFrame.NoFrame)
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.viewport().setStyleSheet("background: transparent;")
        self.scroll.setHorizontalScrollBarPolicy(C.Qt.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(C.Qt.ScrollBarAlwaysOff)

        self.cards_container = W.QWidget()
        self.cards_container.setObjectName("cardsContainer")
        self.cards_container.setAutoFillBackground(False)
        self._cards_layout = W.QVBoxLayout(self.cards_container)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._cards_layout.setSpacing(8)

        self.cards: dict[str, BaseLLMCard] = {
            "openai": OpenAIStatusCard(controller),
            "nvidia": NemotronStatusCard(controller),
            "asus": LocalLLMStatusCard(
                controller, "asus", "ASUS", "Ollama · 127.0.0.1:11434", is_ollama=True
            ),
            "i7": LocalLLMStatusCard(
                controller, "i7", "Lenovo i7", "qwen36-35b · Colibri Vulkan · 10.206.180.162:8000"
            ),
            "i9": LocalLLMStatusCard(
                controller, "i9", "Lenovo i9", "qwen36-35b · Colibri CPU · 10.206.180.49:8000"
            ),
            "gpu2": LocalLLMStatusCard(
                controller, "gpu2", "Lenovo GPU 2", "qwen36-35b · Colibri Vulkan · 10.206.180.58:8000"
            ),
        }

        for key in ("openai", "nvidia", "asus", "i7", "i9", "gpu2"):
            card = self.cards[key]
            card.height_changed.connect(self.fit_to_content)
            self._cards_layout.addWidget(card)

        self.scroll.setWidget(self.cards_container)
        self._body_layout.addWidget(self.scroll, 1)

        self._restore_layout()
        self.fit_to_content()

    def _sync_supervisor_combo(self):
        mode = self.controller.backend.cloud_supervisor.mode
        idx = {
            SupervisorMode.AUTO: 0,
            SupervisorMode.NVIDIA_ONLY: 1,
            SupervisorMode.OPENAI_ONLY: 2,
        }.get(mode, 0)
        self.supervisor_combo.blockSignals(True)
        self.supervisor_combo.setCurrentIndex(idx)
        self.supervisor_combo.blockSignals(False)

    def _on_supervisor_changed(self, index: int):
        mode = (SupervisorMode.AUTO, SupervisorMode.NVIDIA_ONLY, SupervisorMode.OPENAI_ONLY)[index]
        self.controller.set_supervisor_mode(mode)

    def _refresh_all(self):
        self.refresh_all_btn.begin_pending("Refreshing all endpoints…")
        remaining = {"count": len(self.cards), "ok": True}

        def done(ok: bool, _msg: str):
            remaining["count"] -= 1
            remaining["ok"] = remaining["ok"] and ok
            if remaining["count"] <= 0:
                self.refresh_all_btn.complete_from_thread(remaining["ok"], "All endpoints refreshed")

        for key in self.cards:
            if not self.controller.operation(key, "refresh", on_done=done):
                done(True, "")

    def refresh(self, snapshot: dict):
        endpoints = snapshot.get("endpoints", {})
        active_map = snapshot.get("active", {})
        latest_samples: dict[str, dict] = {}
        for s in snapshot.get("samples", [])[-30:]:
            ep_key = s.get("endpoint")
            if ep_key:
                latest_samples[ep_key] = s

        for key, card in self.cards.items():
            ep = endpoints.get(key, {})
            card.update_from_snapshot(
                ep,
                active_count=active_map.get(key, 0),
                sample=latest_samples.get(key),
            )
        if not self.collapsed:
            self.fit_to_content()

    def fit_to_content(self):
        """Tightly fit widget height to visible cards (zero empty space, expands on card open)."""
        if self.collapsed:
            self.setFixedSize(self.FIXED_WIDTH, self.COLLAPSED_HEIGHT)
            return

        # Compute exact card heights at fixed inner width so word-wrapped labels are accounted for
        inner_w = self.FIXED_WIDTH - 24
        self.cards_container.setFixedWidth(inner_w)
        total_cards_h = 0
        for card in self.cards.values():
            card.layout().activate()
            h = card.heightForWidth(inner_w) if card.hasHeightForWidth() else card.sizeHint().height()
            total_cards_h += max(h, card.sizeHint().height())
        spacing = self._cards_layout.spacing() * max(0, len(self.cards) - 1)
        cards_h = total_cards_h + spacing

        sm = self._surface_layout.contentsMargins()
        header_h = self.header.sizeHint().height()
        sup_h = self.sup_widget.sizeHint().height()
        chrome_h = (
            sm.top()
            + sm.bottom()
            + header_h
            + self._surface_layout.spacing()
            + sup_h
            + self._body_layout.spacing()
            + 4  # surface border + slight breathing room
        )
        needed_h = chrome_h + cards_h

        screen = self.screen() or W.QApplication.primaryScreen()
        max_h = (screen.availableGeometry().height() - 36) if screen else 1000
        needs_scroll = needed_h > max_h
        target_h = min(needed_h, max_h)

        self.scroll.setVerticalScrollBarPolicy(
            C.Qt.ScrollBarAsNeeded if needs_scroll else C.Qt.ScrollBarAlwaysOff
        )
        # Allow container width to shrink slightly if vertical scrollbar appears
        self.cards_container.setMinimumWidth(0)
        self.cards_container.setMaximumWidth(16777215)
        if self.height() != target_h or self.width() != self.FIXED_WIDTH:
            self.setFixedSize(self.FIXED_WIDTH, target_h)

    def toggle_pin(self):
        self.pinned = not self.pinned
        self.setWindowFlag(C.Qt.WindowStaysOnTopHint, self.pinned)
        self.pin_btn._variant = "start" if self.pinned else "neutral"
        self.pin_btn._apply_visuals()
        self.show()
        self._save_timer.start(400)

    def toggle_collapse(self):
        if not self.collapsed:
            self.body.hide()
            self.setFixedSize(self.FIXED_WIDTH, self.COLLAPSED_HEIGHT)
            self.collapse_btn._base_label = "+"
            self.collapsed = True
        else:
            self.collapsed = False
            self.body.show()
            self.collapse_btn._base_label = "−"
            self.fit_to_content()
        self.collapse_btn._apply_visuals()
        self._save_timer.start(400)

    def _restore_layout(self):
        try:
            if not self.layout_path.exists():
                return
            data = json.loads(self.layout_path.read_text())
            if not self.wayland and "position" in data:
                self.move(int(data["position"][0]), int(data["position"][1]))
            if data.get("pinned"):
                self.toggle_pin()
            if data.get("collapsed"):
                self.toggle_collapse()
        except Exception:
            pass

    def save_layout(self):
        try:
            self.layout_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "position": [self.x(), self.y()],
                "collapsed": self.collapsed,
                "pinned": self.pinned,
            }
            tmp = self.layout_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(self.layout_path)
        except Exception:
            pass

    def moveEvent(self, event):
        super().moveEvent(event)
        self._save_timer.start(500)

    def closeEvent(self, event):
        event.ignore()
        self.hide()
