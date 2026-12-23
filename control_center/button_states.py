"""Universal asynchronous button state machine for consistent visual feedback.

States: IDLE -> PRESSED -> REQUESTED -> WAITING_FOR_ACKNOWLEDGEMENT -> SUCCESS/FAILED/TIMED_OUT/CANCELLED
Also supports DISABLED state for unavailable actions.
"""

from __future__ import annotations
from enum import Enum
from dataclasses import dataclass, field
from typing import Callable, Optional, Any
import time
import uuid
from PySide6 import QtCore as C, QtWidgets as W, QtGui as G


class ButtonState(Enum):
    """Button lifecycle states."""
    IDLE = "idle"
    PRESSED = "pressed"
    REQUESTED = "requested"
    WAITING_FOR_ACK = "waiting_for_ack"
    SUCCESS = "success"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    DISABLED = "disabled"


# State color mappings for visual feedback
STATE_COLORS = {
    ButtonState.IDLE: "#263441",
    ButtonState.PRESSED: "#365578",
    ButtonState.REQUESTED: "#2A5A8A",
    ButtonState.WAITING_FOR_ACK: "#2A5A8A",
    ButtonState.SUCCESS: "#21634F",
    ButtonState.FAILED: "#803946",
    ButtonState.TIMED_OUT: "#694733",
    ButtonState.CANCELLED: "#694733",
    ButtonState.DISABLED: "#1A2330",
}

STATE_TEXT_COLORS = {
    ButtonState.IDLE: "#E2E8F0",
    ButtonState.PRESSED: "#E2E8F0",
    ButtonState.REQUESTED: "#E2E8F0",
    ButtonState.WAITING_FOR_ACK: "#E2E8F0",
    ButtonState.SUCCESS: "#69DA96",
    ButtonState.FAILED: "#EF7C81",
    ButtonState.TIMED_OUT: "#F39862",
    ButtonState.CANCELLED: "#969FAE",
    ButtonState.DISABLED: "#697786",
}

# State icons for additional visual feedback
STATE_ICONS = {
    ButtonState.IDLE: "",
    ButtonState.PRESSED: "●",
    ButtonState.REQUESTED: "⟳",
    ButtonState.WAITING_FOR_ACK: "⟳",
    ButtonState.SUCCESS: "✓",
    ButtonState.FAILED: "✗",
    ButtonState.TIMED_OUT: "⏱",
    ButtonState.CANCELLED: "○",
    ButtonState.DISABLED: "⊘",
}


@dataclass
class ButtonConfig:
    """Configuration for a stateful button."""
    label: str
    tooltip: str
    action: Callable[[], Any]  # Async action to execute
    timeout_ms: int = 30000  # Timeout for waiting for acknowledgement
    correlation_id: Optional[str] = None
    min_press_duration_ms: int = 100  # Minimum time to show pressed state


class StatefulButton(W.QPushButton):
    """Button with full async lifecycle state machine and visual feedback."""

    # Signals
    state_changed = C.Signal(str)  # ButtonState value
    action_completed = C.Signal(bool, str)  # success, message

    def __init__(self, config: ButtonConfig, parent=None):
        super().__init__(config.label, parent)
        self.config = config
        self._state = ButtonState.IDLE
        self._correlation_id = config.correlation_id or uuid.uuid4().hex[:8]
        self._operation_id = 0
        self._press_timer: Optional[C.QTimer] = None
        self._timeout_timer: Optional[C.QTimer] = None
        self._ack_timer: Optional[C.QTimer] = None
        self._pending_ack = False
        self._original_label = config.label
        self._spinner_frames = ["⟳", "⟲", "⟳", "⟲"]
        self._spinner_index = 0
        self._spinner_timer: Optional[C.QTimer] = None
        self.setToolTip(config.tooltip)
        self.setMinimumHeight(28)
        self.setCursor(C.Qt.PointingHandCursor)
        self.clicked.connect(self._on_clicked)
        self._apply_style(ButtonState.IDLE)

    @property
    def state(self) -> ButtonState:
        return self._state

    @property
    def correlation_id(self) -> str:
        return self._correlation_id

    def _on_clicked(self):
        """Handle button click - transition to PRESSED then REQUESTED."""
        if self._state in (ButtonState.DISABLED, ButtonState.WAITING_FOR_ACK, ButtonState.REQUESTED):
            return  # Ignore duplicate clicks

        self._operation_id += 1
        current_op_id = self._operation_id

        # PRESSED state - immediate visual feedback
        self._transition_to(ButtonState.PRESSED)

        # Minimum press duration before requesting
        self._press_timer = C.QTimer(self)
        self._press_timer.setSingleShot(True)
        self._press_timer.timeout.connect(lambda: self._request_action(current_op_id))
        self._press_timer.start(self.config.min_press_duration_ms)

    def _request_action(self, op_id: int):
        """Transition to REQUESTED and execute the action."""
        if op_id != self._operation_id:
            return  # Superseded by newer click

        self._transition_to(ButtonState.REQUESTED)
        self._pending_ack = True

        # Start timeout timer
        self._timeout_timer = C.QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(lambda: self._on_timeout(op_id))
        self._timeout_timer.start(self.config.timeout_ms)

        # Start spinner animation
        self._start_spinner()

        # Execute the async action
        try:
            result = self.config.action()
            # If action returns a coroutine or future, handle it
            if hasattr(result, '__await__'):
                # For async actions, we'd need an event loop integration
                # For now, assume synchronous or callback-based
                pass
        except Exception as e:
            self._on_failure(op_id, str(e))

    def _start_spinner(self):
        """Start spinner animation for WAITING_FOR_ACK state."""
        self._spinner_index = 0
        self._spinner_timer = C.QTimer(self)
        self._spinner_timer.timeout.connect(self._update_spinner)
        self._spinner_timer.start(200)

    def _update_spinner(self):
        """Update spinner frame."""
        if self._state not in (ButtonState.WAITING_FOR_ACK, ButtonState.REQUESTED):
            self._stop_spinner()
            return
        self._spinner_index = (self._spinner_index + 1) % len(self._spinner_frames)
        self.setText(f"{self._original_label} {self._spinner_frames[self._spinner_index]}")

    def _stop_spinner(self):
        """Stop spinner animation."""
        if self._spinner_timer:
            self._spinner_timer.stop()
            self._spinner_timer = None

    def _transition_to(self, new_state: ButtonState):
        """Transition to a new state with visual updates."""
        self._state = new_state
        self._apply_style(new_state)
        self.state_changed.emit(new_state.value)

    def _apply_style(self, state: ButtonState):
        """Apply visual style for the given state."""
        bg_color = STATE_COLORS.get(state, STATE_COLORS[ButtonState.IDLE])
        text_color = STATE_TEXT_COLORS.get(state, STATE_TEXT_COLORS[ButtonState.IDLE])
        icon = STATE_ICONS.get(state, "")

        if state == ButtonState.WAITING_FOR_ACK:
            # Spinner handles the label
            pass
        elif icon and state not in (ButtonState.IDLE, ButtonState.PRESSED, ButtonState.REQUESTED):
            self.setText(f"{self._original_label} {icon}")
        else:
            self.setText(self._original_label)

        self.setStyleSheet(f"""
            QPushButton {{
                background-color: {bg_color};
                color: {text_color};
                border: 0;
                border-radius: 8px;
                padding: 5px 10px;
                font-weight: 500;
            }}
            QPushButton:disabled {{
                background-color: {STATE_COLORS[ButtonState.DISABLED]};
                color: {STATE_TEXT_COLORS[ButtonState.DISABLED]};
            }}
        """)

        # Update enabled state
        self.setEnabled(state != ButtonState.DISABLED)

    def acknowledge_success(self, message: str = "Success"):
        """Call when the operation succeeds (acknowledged by backend)."""
        if not self._pending_ack:
            return
        self._pending_ack = False
        self._cleanup_timers()
        self._transition_to(ButtonState.SUCCESS)
        self.setToolTip(message)
        self.action_completed.emit(True, message)

        # Auto-return to IDLE after brief success display
        C.QTimer.singleShot(1500, lambda: self._return_to_idle())

    def acknowledge_failure(self, error: str):
        """Call when the operation fails (acknowledged by backend)."""
        if not self._pending_ack:
            return
        self._pending_ack = False
        self._cleanup_timers()
        self._transition_to(ButtonState.FAILED)
        self.setToolTip(f"Failed: {error}")
        self.action_completed.emit(False, error)

        # Auto-return to IDLE after brief failure display
        C.QTimer.singleShot(3000, lambda: self._return_to_idle())

    def _on_timeout(self, op_id: int):
        """Handle timeout waiting for acknowledgement."""
        if op_id != self._operation_id or not self._pending_ack:
            return
        self._pending_ack = False
        self._cleanup_timers()
        self._transition_to(ButtonState.TIMED_OUT)
        self.setToolTip("Operation timed out - no acknowledgement received")
        self.action_completed.emit(False, "Timeout waiting for acknowledgement")

        # Auto-return to IDLE after timeout display
        C.QTimer.singleShot(3000, lambda: self._return_to_idle())

    def _on_failure(self, op_id: int, error: str):
        """Handle immediate action execution failure."""
        if op_id != self._operation_id:
            return
        self._pending_ack = False
        self._cleanup_timers()
        self._transition_to(ButtonState.FAILED)
        self.setToolTip(f"Error: {error}")
        self.action_completed.emit(False, error)
        C.QTimer.singleShot(3000, lambda: self._return_to_idle())

    def _cleanup_timers(self):
        """Stop all active timers."""
        for timer in (self._press_timer, self._timeout_timer, self._spinner_timer):
            if timer:
                timer.stop()
        self._press_timer = None
        self._timeout_timer = None
        self._stop_spinner()

    def _return_to_idle(self):
        """Return to IDLE state."""
        if self._state in (ButtonState.SUCCESS, ButtonState.FAILED, ButtonState.TIMED_OUT, ButtonState.CANCELLED):
            self._transition_to(ButtonState.IDLE)
            self.setToolTip(self.config.tooltip)

    def set_disabled(self, disabled: bool, reason: str = ""):
        """Set button to DISABLED state with reason."""
        if disabled:
            self._transition_to(ButtonState.DISABLED)
            self.setToolTip(reason or "Action not available")
        else:
            self._return_to_idle()
            self.setToolTip(self.config.tooltip)

    def cancel(self):
        """Cancel pending operation."""
        if self._pending_ack:
            self._pending_ack = False
            self._cleanup_timers()
            self._transition_to(ButtonState.CANCELLED)
            C.QTimer.singleShot(1500, lambda: self._return_to_idle())

    def set_correlation_id(self, correlation_id: str):
        """Update correlation ID for new operation batch."""
        self._correlation_id = correlation_id


class AsyncButtonMixin:
    """Mixin for integrating with backend async operations."""

    def __init__(self):
        self._pending_operations: dict[str, StatefulButton] = {}

    def execute_with_button(self, button: StatefulButton, backend_method: Callable, *args, **kwargs):
        """Execute backend method and wire button state to result.

        The backend_method should return a Future or accept callbacks for
        success/failure/acknowledgement.
        """
        correlation_id = uuid.uuid4().hex
        button.set_correlation_id(correlation_id)

        def on_success(result):
            button.acknowledge_success("Operation completed")

        def on_failure(error):
            button.acknowledge_failure(str(error))

        def on_acknowledged():
            # Backend acknowledged receipt, now waiting for result
            button._transition_to(ButtonState.WAITING_FOR_ACK)

        # Execute backend method with callbacks
        try:
            backend_method(*args, on_success=on_success, on_failure=on_failure, on_acknowledged=on_acknowledged, **kwargs)
        except Exception as e:
            button.acknowledge_failure(str(e))


def create_stateful_button(label: str, tooltip: str, action: Callable, timeout_ms: int = 30000, parent=None) -> StatefulButton:
    """Factory function to create a configured stateful button."""
    config = ButtonConfig(label=label, tooltip=tooltip, action=action, timeout_ms=timeout_ms)
    return StatefulButton(config, parent)


# Convenience functions for common button types
def create_service_button(controller, key: str, action: str, parent=None) -> StatefulButton:
    """Create a stateful button for service operations (start/stop/restart)."""
    action_labels = {
        'start': ('▶', 'Start designated service'),
        'stop': ('■', 'Stop designated service'),
        'restart': ('↻', 'Restart designated service'),
        'load': ('↥', 'Load installed model'),
        'unload': ('↧', 'Unload selected model'),
        'probe': ('▷', 'Short independent inference probe'),
        'refresh': ('↻', 'Refresh provider authentication'),
        'diagnostics': ('⋯', 'Refresh diagnostics'),
    }
    label, tooltip = action_labels.get(action, (action, f'{action.title()} service'))

    def button_action():
        return controller.operation(key, action)

    return create_stateful_button(label, tooltip, button_action, timeout_ms=90000, parent=parent)


def create_refresh_button(controller, key: str, parent=None) -> StatefulButton:
    """Create a stateful refresh button."""

    def button_action():
        return controller.operation(key, 'refresh')

    return create_stateful_button('↻', 'Refresh status', button_action, timeout_ms=10000, parent=parent)