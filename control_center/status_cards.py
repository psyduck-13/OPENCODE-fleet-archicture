"""Status cards for the unified Status page."""
from __future__ import annotations

from PySide6 import QtCore as C, QtWidgets as W, QtGui as G
from .button_states import (
    ButtonState, StatefulButton, create_service_button, create_refresh_button
)

# Color constants
COLORS = {
    'openai': '#A78BFA',
    'nvidia': '#91CF42',
    'asus': '#22B994',
    'i7': '#3999EC',
    'i9': '#E8A23B',
    'gpu2': '#6C5CE7',
}

def _colored_dot(color: str) -> W.QLabel:
    dot = W.QLabel()
    dot.setFixedSize(12, 12)
    dot.setStyleSheet(f"background-color: {color}; border-radius: 6px;")
    return dot

class EndpointControls(W.QWidget):
    """Widget with standard endpoint control buttons using stateful buttons."""
    def __init__(self, controller=None, key=None, models=False, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.key = key
        self.buttons = {}
        self.models = None
        layout = W.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if models:
            self.models = W.QComboBox()
            self.models.setMinimumWidth(80)
            self.models.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Fixed)
            self.models.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
            layout.addWidget(self.models, 1)
            actions = [('load', 'Load installed model'), ('unload', 'Unload selected model'), ('probe', 'Short independent inference probe')]
        else:
            actions = [('start', 'Start designated service'), ('stop', 'Stop designated service'), ('restart', 'Restart designated service'), ('diagnostics', 'Refresh diagnostics')]
            if key in ('i7', 'i9', 'gpu2'):
                actions.append(('probe', 'Short independent inference probe'))
            if key in ('nvidia', 'openai'):
                actions = [('refresh', 'Refresh provider authentication'), ('diagnostics', 'Provider diagnostics')]
        for action, tip in actions:
            if action in ('load', 'unload', 'probe', 'start', 'stop', 'restart', 'refresh', 'diagnostics'):
                b = create_service_button(controller, key, action, self)
            else:
                b = W.QPushButton(action)
                b.setToolTip(tip)
            self.buttons[action] = b
            b.setEnabled(action in ('refresh', 'diagnostics'))
            layout.addWidget(b)
        self.setLayout(layout)

    def refresh(self, ep):
        enabled = bool(ep.get('management'))
        designated = bool(ep.get('managed_service'))
        reason = ep.get('management_detail', 'Management not verified')
        connected = bool(ep.get('connected'))
        inference_ready = bool(ep.get('inference_ready'))
        installed = bool(ep.get('installed'))

        for action, b in self.buttons.items():
            allowed = True
            if action == 'start':
                allowed = enabled
            elif action in ('stop', 'restart'):
                allowed = enabled and designated
            elif action in ('load', 'unload'):
                allowed = connected and installed and self.key == 'asus'
            elif action == 'probe':
                allowed = connected and (installed if self.key == 'asus' else inference_ready)
            
            if isinstance(b, StatefulButton):
                b.set_disabled(not allowed, reason if not allowed else "")
            else:
                b.setEnabled(allowed)
            
            if action in ('start', 'stop', 'restart', 'load', 'unload', 'probe'):
                if hasattr(b, 'setToolTip'):
                    b.setToolTip(f"{action.title()} designated service · {reason}" if action in ('start', 'stop', 'restart') else f"{action.title()} model · {reason}")

        if self.models:
            models = ep.get('installed', [])
            if models != [self.models.itemText(i) for i in range(self.models.count())]:
                selected = self.models.currentText()
                self.models.clear()
                self.models.addItems(models)
                if selected in models:
                    self.models.setCurrentText(selected)

    def set_enabled(self, enabled: bool):
        for btn in self.children():
            if isinstance(btn, (W.QPushButton, StatefulButton)):
                btn.setEnabled(enabled)

class StatusCardWidget(W.QFrame):
    """Base status card with dot, title, telemetry, progress bar, and expandable panel."""
    def __init__(self, title: str, color: str, telemetry: str = "", parent=None):
        super().__init__(parent)
        self.setFrameShape(W.QFrame.StyledPanel)
        self.setFrameShadow(W.QFrame.Raised)
        self.color = color
        main_layout = W.QVBoxLayout(self)
        header_layout = W.QHBoxLayout()
        header_layout.addWidget(_colored_dot(color))
        self.title_lbl = W.QLabel(title)
        header_layout.addWidget(self.title_lbl)
        header_layout.addStretch()
        self.toggle_btn = W.QPushButton("▶")
        self.toggle_btn.setFixedSize(20, 20)
        self.toggle_btn.setFlat(True)
        self.toggle_btn.clicked.connect(self.toggle_details)
        header_layout.addWidget(self.toggle_btn)
        main_layout.addLayout(header_layout)
        self.model_backend_lbl = W.QLabel(telemetry)
        main_layout.addWidget(self.model_backend_lbl)
        self.progress_bar = W.QProgressBar()
        self.progress_bar.setFixedHeight(4)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setStyleSheet(f"QProgressBar::chunk {{background-color: {color};}}")
        main_layout.addWidget(self.progress_bar)
        self.detail_frame = W.QFrame()
        self.detail_frame.setVisible(False)
        self.detail_layout = W.QVBoxLayout(self.detail_frame)
        main_layout.addWidget(self.detail_frame)
        self.setLayout(main_layout)

    def toggle_details(self):
        visible = not self.detail_frame.isVisible()
        self.detail_frame.setVisible(visible)
        self.toggle_btn.setText("▼" if visible else "▶")

# Specific card implementations
class NVIDIACard(StatusCardWidget):
    """Enhanced NVIDIA Nemotron cloud supervisor card."""
    def __init__(self, parent=None):
        super().__init__(title="NVIDIA Nemotron", color="#91CF42", telemetry="Supervisor: NVIDIA Nemotron 3 Ultra", parent=parent)
        # Auth status
        self.auth_status = W.QLabel("Auth: checking...")
        # Supervisor designation
        self.designation_lbl = W.QLabel("Designation: Active Supervisor")
        # State
        self.state_lbl = W.QLabel("State: READY")
        # Throughput
        self.throughput_lbl = W.QLabel("Throughput: — tok/s")
        # Request counts, latency, token usage, rate limit
        self.request_counts = W.QLabel("Requests: 0")
        self.latency_lbl = W.QLabel("Latency: — ms")
        self.token_usage_lbl = W.QLabel("Tokens: 0")
        self.rate_limit_lbl = W.QLabel("Rate Limit Events: 0")
        # Failover info
        self.cooldown_lbl = W.QLabel("Cooldown: —")
        self.recovery_lbl = W.QLabel("Recovery Probes: 0/2")
        self.fallback_tasks_lbl = W.QLabel("Fallback Tasks: 0")
        self.failover_reason_lbl = W.QLabel("Last Failover: —")
        self.failover_reason_lbl.setWordWrap(True)
        # Controls
        self.controls = EndpointControls()
        # Refresh button
        self.refresh_btn = W.QPushButton("Refresh")
        self.refresh_btn.setToolTip("Poll NVIDIA endpoint for current status")
        self.refresh_btn.clicked.connect(self._on_refresh)
        # Assemble detail layout
        self.detail_layout.addWidget(self.auth_status)
        self.detail_layout.addWidget(self.designation_lbl)
        self.detail_layout.addWidget(self.state_lbl)
        self.detail_layout.addWidget(self.throughput_lbl)
        self.detail_layout.addWidget(self.request_counts)
        self.detail_layout.addWidget(self.latency_lbl)
        self.detail_layout.addWidget(self.token_usage_lbl)
        self.detail_layout.addWidget(self.rate_limit_lbl)
        self.detail_layout.addWidget(self.cooldown_lbl)
        self.detail_layout.addWidget(self.recovery_lbl)
        self.detail_layout.addWidget(self.fallback_tasks_lbl)
        self.detail_layout.addWidget(self.failover_reason_lbl)
        self.detail_layout.addWidget(self.refresh_btn)
        self.detail_layout.addWidget(self.controls)

    def _on_refresh(self):
        if hasattr(self, 'controller') and self.controller:
            self.controller.operation('nvidia', 'refresh')

    def update_from_snapshot(self, ep):
        """Update card from endpoint snapshot."""
        self.auth_status.setText(f"Auth: {ep.get('auth', 'unknown')}")
        
        provider_state = ep.get('provider_state', 'unknown')
        designation = ep.get('designation', 'Standby')
        self.designation_lbl.setText(f"Designation: {designation}")
        self.state_lbl.setText(f"State: {provider_state.upper()}")
        
        self.throughput_lbl.setText(f"Throughput: {ep.get('rate', '—')} tok/s")
        self.request_counts.setText(f"Requests: {ep.get('total_requests', 0)}")
        self.latency_lbl.setText(f"Latency: {ep.get('latency', '—')} ms")
        self.token_usage_lbl.setText(f"Tokens: {ep.get('total_tokens', 0)}")
        self.rate_limit_lbl.setText(f"Rate Limit Events: {ep.get('rate_limit_events', 0)}")
        
        cooldown = ep.get('cooldown_remaining', 0)
        if cooldown > 0:
            mins = int(cooldown // 60)
            secs = int(cooldown % 60)
            self.cooldown_lbl.setText(f"Cooldown: {mins}m {secs}s")
        else:
            self.cooldown_lbl.setText("Cooldown: —")
        
        probes = ep.get('recovery_probes_passed', 0)
        self.recovery_lbl.setText(f"Recovery Probes: {probes}/2")
        
        self.fallback_tasks_lbl.setText(f"Fallback Tasks: {ep.get('tasks_completed_fallback', 0)}")
        
        reason = ep.get('last_failure_reason', '—')
        self.failover_reason_lbl.setText(f"Last Failover: {reason}")


class OpenAICard(StatusCardWidget):
    """Enhanced OpenAI GPT cloud supervisor card."""
    def __init__(self, parent=None):
        super().__init__(title="OpenAI GPT", color="#A78BFA", telemetry="Supervisor: OpenAI GPT-6.2 Sol", parent=parent)
        # Auth status
        self.auth_status = W.QLabel("Auth: checking...")
        # Supervisor designation
        self.designation_lbl = W.QLabel("Designation: Standby")
        # State
        self.state_lbl = W.QLabel("State: READY")
        # Throughput
        self.throughput_lbl = W.QLabel("Throughput: — tok/s")
        # Request counts, latency, token usage, rate limit
        self.request_counts = W.QLabel("Requests: 0")
        self.latency_lbl = W.QLabel("Latency: — ms")
        self.token_usage_lbl = W.QLabel("Tokens: 0")
        self.rate_limit_lbl = W.QLabel("Rate Limit Events: 0")
        # Failover info
        self.cooldown_lbl = W.QLabel("Cooldown: —")
        self.recovery_lbl = W.QLabel("Recovery Probes: 0/2")
        self.fallback_tasks_lbl = W.QLabel("Fallback Tasks: 0")
        self.failover_reason_lbl = W.QLabel("Last Failover: —")
        self.failover_reason_lbl.setWordWrap(True)
        # Controls
        self.controls = EndpointControls()
        # Refresh button
        self.refresh_btn = W.QPushButton("Refresh")
        self.refresh_btn.setToolTip("Poll OpenAI endpoint for current status")
        self.refresh_btn.clicked.connect(self._on_refresh)
        # Assemble detail layout
        self.detail_layout.addWidget(self.auth_status)
        self.detail_layout.addWidget(self.designation_lbl)
        self.detail_layout.addWidget(self.state_lbl)
        self.detail_layout.addWidget(self.throughput_lbl)
        self.detail_layout.addWidget(self.request_counts)
        self.detail_layout.addWidget(self.latency_lbl)
        self.detail_layout.addWidget(self.token_usage_lbl)
        self.detail_layout.addWidget(self.rate_limit_lbl)
        self.detail_layout.addWidget(self.cooldown_lbl)
        self.detail_layout.addWidget(self.recovery_lbl)
        self.detail_layout.addWidget(self.fallback_tasks_lbl)
        self.detail_layout.addWidget(self.failover_reason_lbl)
        self.detail_layout.addWidget(self.refresh_btn)
        self.detail_layout.addWidget(self.controls)

    def _on_refresh(self):
        if hasattr(self, 'controller') and self.controller:
            self.controller.operation('openai', 'refresh')

    def update_from_snapshot(self, ep):
        """Update card from endpoint snapshot."""
        self.auth_status.setText(f"Auth: {ep.get('auth', 'unknown')}")
        
        provider_state = ep.get('provider_state', 'unknown')
        designation = ep.get('designation', 'Standby')
        self.designation_lbl.setText(f"Designation: {designation}")
        self.state_lbl.setText(f"State: {provider_state.upper()}")
        
        self.throughput_lbl.setText(f"Throughput: {ep.get('rate', '—')} tok/s")
        self.request_counts.setText(f"Requests: {ep.get('total_requests', 0)}")
        self.latency_lbl.setText(f"Latency: {ep.get('latency', '—')} ms")
        self.token_usage_lbl.setText(f"Tokens: {ep.get('total_tokens', 0)}")
        self.rate_limit_lbl.setText(f"Rate Limit Events: {ep.get('rate_limit_events', 0)}")
        
        cooldown = ep.get('cooldown_remaining', 0)
        if cooldown > 0:
            mins = int(cooldown // 60)
            secs = int(cooldown % 60)
            self.cooldown_lbl.setText(f"Cooldown: {mins}m {secs}s")
        else:
            self.cooldown_lbl.setText("Cooldown: —")
        
        probes = ep.get('recovery_probes_passed', 0)
        self.recovery_lbl.setText(f"Recovery Probes: {probes}/2")
        
        self.fallback_tasks_lbl.setText(f"Fallback Tasks: {ep.get('tasks_completed_fallback', 0)}")
        
        reason = ep.get('last_failure_reason', '—')
        self.failover_reason_lbl.setText(f"Last Failover: {reason}")

class ASUSCard(StatusCardWidget):
    def __init__(self, parent=None):
        super().__init__(title="ASUS Card", color="#22B994", telemetry="Model: ASUS / Backend: ASUS", parent=parent)
        # Model selector
        self.model_selector = W.QComboBox()
        self.model_selector.addItems(["gpt-oss:20b", "gemma4:12b", "devstral-small-2:24b"])
        # Buttons
        self.load_btn = W.QPushButton("Load")
        self.unload_btn = W.QPushButton("Unload")
        self.probe_btn = W.QPushButton("Probe")
        # Installed models list
        self.installed_list = W.QListWidget()
        self.installed_list.addItems(["gpt-oss:20b", "gemma4:12b", "devstral-small-2:24b"])
        # Detail layout
        self.detail_layout.addWidget(W.QLabel("Model Selector:"))
        self.detail_layout.addWidget(self.model_selector)
        btn_layout = W.QHBoxLayout()
        btn_layout.addWidget(self.load_btn)
        btn_layout.addWidget(self.unload_btn)
        btn_layout.addWidget(self.probe_btn)
        self.detail_layout.addLayout(btn_layout)
        self.detail_layout.addWidget(W.QLabel("Installed Models:"))
        self.detail_layout.addWidget(self.installed_list)

class I7Card(StatusCardWidget):
    def __init__(self, parent=None):
        super().__init__(title="Lenovo i7", color="#3999EC", telemetry="Lenovo i7 · Colibri Vulkan · 10.206.180.162:8000", parent=parent)
        self.controls = EndpointControls()
        self.detail_layout.addWidget(self.controls)
        # Telemetry labels
        self.service_lbl = W.QLabel("Service: checking...")
        self.model_lbl = W.QLabel("Model: qwen36-35b")
        self.backend_lbl = W.QLabel("Backend: Vulkan")
        self.active_lbl = W.QLabel("Active: unknown")
        self.rate_lbl = W.QLabel("Rate: — tok/s")
        self.context_lbl = W.QLabel("Context: — / 16384")
        self.cpu_lbl = W.QLabel("CPU: —%")
        self.gpu_lbl = W.QLabel("GPU: —%")
        self.vram_lbl = W.QLabel("VRAM: — / — GB")
        self.ram_lbl = W.QLabel("RAM: — / — GB")
        self.last_ok_lbl = W.QLabel("Last OK: never")
        self.error_lbl = W.QLabel("Error: —")
        self.error_lbl.setWordWrap(True)
        self.detail_layout.addWidget(self.service_lbl)
        self.detail_layout.addWidget(self.model_lbl)
        self.detail_layout.addWidget(self.backend_lbl)
        self.detail_layout.addWidget(self.active_lbl)
        self.detail_layout.addWidget(self.rate_lbl)
        self.detail_layout.addWidget(self.context_lbl)
        self.detail_layout.addWidget(self.cpu_lbl)
        self.detail_layout.addWidget(self.gpu_lbl)
        self.detail_layout.addWidget(self.vram_lbl)
        self.detail_layout.addWidget(self.ram_lbl)
        self.detail_layout.addWidget(self.last_ok_lbl)
        self.detail_layout.addWidget(self.error_lbl)

    def update_from_snapshot(self, ep):
        """Update card from endpoint snapshot."""
        self.service_lbl.setText(f"Service: {ep.get('service', 'unknown')}")
        self.model_lbl.setText(f"Model: {ep.get('model', 'qwen36-35b')}")
        backend = ep.get('backend', 'Vulkan')
        self.backend_lbl.setText(f"Backend: {backend}")
        
        active = ep.get('active')
        if active is True:
            self.active_lbl.setText("Active: YES (generating)")
        elif active is False:
            self.active_lbl.setText("Active: NO (idle)")
        else:
            self.active_lbl.setText("Active: unknown")
        
        rate = ep.get('rate')
        self.rate_lbl.setText(f"Rate: {rate:.1f} tok/s" if rate else "Rate: — tok/s")
        
        context = ep.get('context')
        capacity = ep.get('capacity', 16384)
        self.context_lbl.setText(f"Context: {context} / {capacity}" if context else f"Context: — / {capacity}")
        
        cpu = ep.get('cpu')
        self.cpu_lbl.setText(f"CPU: {cpu:.1f}%" if cpu else "CPU: —%")
        
        gpu = ep.get('gpu')
        self.gpu_lbl.setText(f"GPU: {gpu:.1f}%" if gpu else "GPU: —%")
        
        vram_used = ep.get('vram_used_gb')
        vram_total = ep.get('vram_total_gb')
        self.vram_lbl.setText(f"VRAM: {vram_used:.2f} / {vram_total:.2f} GB" if vram_used and vram_total else "VRAM: — / — GB")
        
        ram_used = ep.get('ram_used')
        ram_total = ep.get('ram_total')
        if ram_used and ram_total:
            self.ram_lbl.setText(f"RAM: {ram_used/1024**3:.2f} / {ram_total/1024**3:.2f} GB")
        else:
            self.ram_lbl.setText("RAM: — / — GB")
        
        last_ok = ep.get('last_success')
        if last_ok:
            import time
            self.last_ok_lbl.setText(f"Last OK: {time.strftime('%H:%M:%S', time.localtime(last_ok))}")
        else:
            self.last_ok_lbl.setText("Last OK: never")
        
        error = ep.get('error')
        self.error_lbl.setText(f"Error: {error}" if error else "Error: —")


class I9Card(StatusCardWidget):
    def __init__(self, parent=None):
        super().__init__(title="Lenovo i9", color="#E8A23B", telemetry="Lenovo i9 · Colibri CPU · 10.206.180.49:8000", parent=parent)
        self.controls = EndpointControls()
        self.detail_layout.addWidget(self.controls)
        # Telemetry labels
        self.service_lbl = W.QLabel("Service: checking...")
        self.model_lbl = W.QLabel("Model: qwen36-35b")
        self.backend_lbl = W.QLabel("Backend: CPU")
        self.active_lbl = W.QLabel("Active: unknown")
        self.rate_lbl = W.QLabel("Rate: — tok/s")
        self.context_lbl = W.QLabel("Context: — / 16384")
        self.cpu_lbl = W.QLabel("CPU: —%")
        self.gpu_lbl = W.QLabel("GPU: —%")
        self.vram_lbl = W.QLabel("VRAM: — / — GB")
        self.ram_lbl = W.QLabel("RAM: — / — GB")
        self.last_ok_lbl = W.QLabel("Last OK: never")
        self.error_lbl = W.QLabel("Error: —")
        self.error_lbl.setWordWrap(True)
        self.detail_layout.addWidget(self.service_lbl)
        self.detail_layout.addWidget(self.model_lbl)
        self.detail_layout.addWidget(self.backend_lbl)
        self.detail_layout.addWidget(self.active_lbl)
        self.detail_layout.addWidget(self.rate_lbl)
        self.detail_layout.addWidget(self.context_lbl)
        self.detail_layout.addWidget(self.cpu_lbl)
        self.detail_layout.addWidget(self.gpu_lbl)
        self.detail_layout.addWidget(self.vram_lbl)
        self.detail_layout.addWidget(self.ram_lbl)
        self.detail_layout.addWidget(self.last_ok_lbl)
        self.detail_layout.addWidget(self.error_lbl)

    def update_from_snapshot(self, ep):
        """Update card from endpoint snapshot."""
        self.service_lbl.setText(f"Service: {ep.get('service', 'unknown')}")
        self.model_lbl.setText(f"Model: {ep.get('model', 'qwen36-35b')}")
        backend = ep.get('backend', 'CPU')
        self.backend_lbl.setText(f"Backend: {backend}")
        
        active = ep.get('active')
        if active is True:
            self.active_lbl.setText("Active: YES (generating)")
        elif active is False:
            self.active_lbl.setText("Active: NO (idle)")
        else:
            self.active_lbl.setText("Active: unknown")
        
        rate = ep.get('rate')
        self.rate_lbl.setText(f"Rate: {rate:.1f} tok/s" if rate else "Rate: — tok/s")
        
        context = ep.get('context')
        capacity = ep.get('capacity', 16384)
        self.context_lbl.setText(f"Context: {context} / {capacity}" if context else f"Context: — / {capacity}")
        
        cpu = ep.get('cpu')
        self.cpu_lbl.setText(f"CPU: {cpu:.1f}%" if cpu else "CPU: —%")
        
        gpu = ep.get('gpu')
        self.gpu_lbl.setText(f"GPU: {gpu:.1f}%" if gpu else "GPU: —%")
        
        vram_used = ep.get('vram_used_gb')
        vram_total = ep.get('vram_total_gb')
        self.vram_lbl.setText(f"VRAM: {vram_used:.2f} / {vram_total:.2f} GB" if vram_used and vram_total else "VRAM: — / — GB")
        
        ram_used = ep.get('ram_used')
        ram_total = ep.get('ram_total')
        if ram_used and ram_total:
            self.ram_lbl.setText(f"RAM: {ram_used/1024**3:.2f} / {ram_total/1024**3:.2f} GB")
        else:
            self.ram_lbl.setText("RAM: — / — GB")
        
        last_ok = ep.get('last_success')
        if last_ok:
            import time
            self.last_ok_lbl.setText(f"Last OK: {time.strftime('%H:%M:%S', time.localtime(last_ok))}")
        else:
            self.last_ok_lbl.setText("Last OK: never")
        
        error = ep.get('error')
        self.error_lbl.setText(f"Error: {error}" if error else "Error: —")


class GPU2Card(StatusCardWidget):
    def __init__(self, parent=None):
        super().__init__(title="Lenovo GPU 2", color="#6C5CE7", telemetry="Lenovo GPU 2 · Colibri Vulkan · 10.206.180.58:8000", parent=parent)
        self.controls = EndpointControls()
        self.detail_layout.addWidget(self.controls)
        # Telemetry labels
        self.service_lbl = W.QLabel("Service: checking...")
        self.model_lbl = W.QLabel("Model: qwen36-35b")
        self.backend_lbl = W.QLabel("Backend: Vulkan")
        self.active_lbl = W.QLabel("Active: unknown")
        self.rate_lbl = W.QLabel("Rate: — tok/s")
        self.context_lbl = W.QLabel("Context: — / 16384")
        self.cpu_lbl = W.QLabel("CPU: —%")
        self.gpu_lbl = W.QLabel("GPU: —%")
        self.vram_lbl = W.QLabel("VRAM: — / — GB")
        self.ram_lbl = W.QLabel("RAM: — / — GB")
        self.last_ok_lbl = W.QLabel("Last OK: never")
        self.error_lbl = W.QLabel("Error: —")
        self.error_lbl.setWordWrap(True)
        self.detail_layout.addWidget(self.service_lbl)
        self.detail_layout.addWidget(self.model_lbl)
        self.detail_layout.addWidget(self.backend_lbl)
        self.detail_layout.addWidget(self.active_lbl)
        self.detail_layout.addWidget(self.rate_lbl)
        self.detail_layout.addWidget(self.context_lbl)
        self.detail_layout.addWidget(self.cpu_lbl)
        self.detail_layout.addWidget(self.gpu_lbl)
        self.detail_layout.addWidget(self.vram_lbl)
        self.detail_layout.addWidget(self.ram_lbl)
        self.detail_layout.addWidget(self.last_ok_lbl)
        self.detail_layout.addWidget(self.error_lbl)

    def update_from_snapshot(self, ep):
        """Update card from endpoint snapshot."""
        self.service_lbl.setText(f"Service: {ep.get('service', 'unknown')}")
        self.model_lbl.setText(f"Model: {ep.get('model', 'qwen36-35b')}")
        backend = ep.get('backend', 'Vulkan')
        self.backend_lbl.setText(f"Backend: {backend}")
        
        active = ep.get('active')
        if active is True:
            self.active_lbl.setText("Active: YES (generating)")
        elif active is False:
            self.active_lbl.setText("Active: NO (idle)")
        else:
            self.active_lbl.setText("Active: unknown")
        
        rate = ep.get('rate')
        self.rate_lbl.setText(f"Rate: {rate:.1f} tok/s" if rate else "Rate: — tok/s")
        
        context = ep.get('context')
        capacity = ep.get('capacity', 16384)
        self.context_lbl.setText(f"Context: {context} / {capacity}" if context else f"Context: — / {capacity}")
        
        cpu = ep.get('cpu')
        self.cpu_lbl.setText(f"CPU: {cpu:.1f}%" if cpu else "CPU: —%")
        
        gpu = ep.get('gpu')
        self.gpu_lbl.setText(f"GPU: {gpu:.1f}%" if gpu else "GPU: —%")
        
        vram_used = ep.get('vram_used_gb')
        vram_total = ep.get('vram_total_gb')
        self.vram_lbl.setText(f"VRAM: {vram_used:.2f} / {vram_total:.2f} GB" if vram_used and vram_total else "VRAM: — / — GB")
        
        ram_used = ep.get('ram_used')
        ram_total = ep.get('ram_total')
        if ram_used and ram_total:
            self.ram_lbl.setText(f"RAM: {ram_used/1024**3:.2f} / {ram_total/1024**3:.2f} GB")
        else:
            self.ram_lbl.setText("RAM: — / — GB")
        
        last_ok = ep.get('last_success')
        if last_ok:
            import time
            self.last_ok_lbl.setText(f"Last OK: {time.strftime('%H:%M:%S', time.localtime(last_ok))}")
        else:
            self.last_ok_lbl.setText("Last OK: never")
        
        error = ep.get('error')
        self.error_lbl.setText(f"Error: {error}" if error else "Error: —")

# Define card order and factory
# 6 primary cards: OpenAI GPT, NVIDIA Nemotron, ASUS TUF A14, Lenovo i7, Lenovo i9, Lenovo GPU 2
CARD_ORDER = [OpenAICard, NVIDIACard, ASUSCard, I7Card, I9Card, GPU2Card]

def create_primary_cards():
    return [cls() for cls in CARD_ORDER]

__all__ = [
    "EndpointControls",
    "StatusCardWidget",
    "NVIDIACard",
    "OpenAICard",
    "ASUSCard",
    "I7Card",
    "I9Card",
    "GPU2Card",
    "CARD_ORDER",
    "create_primary_cards",
]