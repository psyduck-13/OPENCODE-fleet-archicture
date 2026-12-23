"""Reusable module views and frameless, arbitrary widget groups."""
import csv
import json
import math
import time
from pathlib import Path
from shiboken6 import isValid
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W
import pyqtgraph as pg
from .fleet import lifecycle
from .core import MODULES, WORKFLOW, COLORS, LayoutStore
from .status_cards import (
    EndpointControls,
    StatusCardWidget,
    NVIDIACard,
    OpenAICard,
    ASUSCard,
    I7Card,
    I9Card,
    GPU2Card,
    CARD_ORDER,
    create_primary_cards,
)

STYLE = '''
QWidget { color:#E2E8F0; font-family:Ubuntu Sans; font-size:12px; }
QToolButton#segment { background:transparent; color:#A6B1BF; }
QToolButton#segment:checked { background:#263441; color:#E2E8F0; }
QLabel#secondary { color:#A6B1BF; }
QFrame#surface { background:#10151D; border-radius:18px; }
QWidget#card { background:#1B2430; border-radius:11px; }
QLabel { background:transparent; }
QToolButton,QPushButton,QComboBox { background:#263441; border:0; border-radius:8px; padding:5px; }
QToolButton:checked,QPushButton:checked { background:#365578; }
QToolButton:disabled { color:#697786; }
QLineEdit,QPlainTextEdit,QTableWidget,QGraphicsView { background:#1C2732; border:0; border-radius:10px; padding:4px; }
QProgressBar { background:#354353; border:0; border-radius:2px; height:4px; }
QProgressBar::chunk { background:#22B994; border-radius:2px; }
QScrollArea { background:transparent; border:0; }
QScrollBar:vertical { background:#10151D; width:5px; }
QScrollBar::handle:vertical { background:#354353; border-radius:2px; }
QHeaderView::section { background:#263441; border:0; }
QToolTip { background:#263441; color:#E2E8F0; }
'''
COLORS = {'asus': '#22B994', 'i7': '#3999EC', 'i9': '#E8A23B', 'gpu2': '#6C5CE7', 'cloud': '#A78BFA', 'nvidia': '#91CF42', 'openai': '#A78BFA'}

def button(label, tooltip, callback):
    b = W.QToolButton()
    b.setMinimumSize(22, 22)
    b.setText(label)
    b.setToolTip(tooltip)
    b.clicked.connect(callback)
    return b

def row(parent):
    layout = W.QHBoxLayout(parent)
    layout.setContentsMargins(3, 2, 3, 2)
    layout.setSpacing(4)
    return layout

def value(v, suffix=''):
    return '—' if v is None else (f'{v:.1f}' if isinstance(v, float) else str(v)) + suffix

class EndpointControls(W.QWidget):
    """Inline management controls; permission state always comes from the shared backend."""
    def __init__(self, controller, key, models=False):
        super().__init__()
        self.controller = controller
        self.key = key
        self.buttons = {}
        self.models = None
        box = row(self)
        box.setContentsMargins(0, 0, 0, 0)
        if models:
            self.models = W.QComboBox()
            self.models.setMinimumWidth(80)
            self.models.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Fixed)
            self.models.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.addWidget(self.models, 1)
            actions = [('↥', 'load', 'Load installed model'), ('↧', 'unload', 'Unload selected model'), ('▷', 'probe', 'Short independent inference probe')]
        else:
            actions = [('▶', 'start', 'Start designated service'), ('■', 'stop', 'Stop designated service'), ('↻', 'restart', 'Restart designated service'), ('⋯', 'diagnostics', 'Refresh diagnostics')]
            if key in ('i7', 'i9'):
                actions.append(('▷', 'probe', 'Short independent inference probe'))
            if key == 'cloud':
                actions = [('↻', 'refresh', 'Refresh provider authentication'), ('⋯', 'diagnostics', 'Provider diagnostics')]
        for label, action, tip in actions:
            b = button(label, tip, lambda checked=False, a=action: controller.operation(key, a, self.models.currentText() if self.models else None))
            self.buttons[action] = b
            b.setEnabled(action in ('refresh', 'diagnostics'))
            box.addWidget(b)
        self.setLayout(box)

    def refresh(self, ep):
        enabled = bool(ep.get('management'))
        designated = bool(ep.get('managed_service'))
        reason = ep.get('management_detail', 'Management not verified')
        for action, b in self.buttons.items():
            allowed = True
            if action == 'start':
                allowed = enabled
            if action in ('stop', 'restart'):
                allowed = enabled and designated
            if action in ('load', 'unload', 'probe'):
                allowed = bool(ep.get('connected')) and (bool(ep.get('installed')) if self.key == 'asus' else bool(ep.get('inference_ready')))
            b.setEnabled(allowed)
            if action in ('start', 'stop', 'restart'):
                b.setToolTip(action.title() + ' designated service · ' + reason)
        if self.models:
            models = ep.get('installed', [])
            if models != [self.models.itemText(i) for i in range(self.models.count())]:
                selected = self.models.currentText()
                self.models.clear()
                self.models.addItems(models)
                if selected in models:
                    self.models.setCurrentText(selected)

class StatusView(W.QWidget):
    """Minimal status view - UnifiedWindow will populate with cards."""
    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.rows = {}
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(5, 2, 5, 3)
        layout.setSpacing(4)
        # Manager Selector at top (deprecated - UnifiedWindow has its own)
        self.manager_selector = W.QComboBox()
        self.manager_selector.addItems(['AUTO (NVIDIA → OpenAI)', 'NVIDIA Only', 'OpenAI Only'])
        self.manager_selector.setToolTip('Select cloud supervisor mode')
        self.manager_selector.currentIndexChanged.connect(self._on_manager_changed)
        manager_layout = W.QHBoxLayout()
        manager_layout.addWidget(W.QLabel('Cloud Supervisor:'))
        manager_layout.addWidget(self.manager_selector, 1)
        layout.addLayout(manager_layout)

    def _on_manager_changed(self, index):
        import json
        from control_center.cloud_supervisor import SupervisorMode
        config_path = Path('opencode.json')
        if config_path.exists():
            config = json.loads(config_path.read_text())
            if index == 0:  # AUTO
                config['supervisor_mode'] = 'auto'
                config['model'] = 'nvidia/nvidia/nemotron-3-ultra-550b-a55b'
            elif index == 1:  # NVIDIA Only
                config['supervisor_mode'] = 'nvidia_only'
                config['model'] = 'nvidia/nvidia/nemotron-3-ultra-550b-a55b'
            else:  # OpenAI Only
                config['supervisor_mode'] = 'openai_only'
                config['model'] = 'openai/gpt-6.2-sol'
            config_path.write_text(json.dumps(config, indent=2))
            
            # Update cloud supervisor mode
            if hasattr(self.controller, 'backend') and hasattr(self.controller.backend, 'cloud_supervisor'):
                mode = SupervisorMode(config['supervisor_mode'])
                self.controller.backend.cloud_supervisor.set_mode(mode)
        if hasattr(self.controller, 'manager'):
            self.controller.manager.save_later()

    def refresh(self, snapshot):
        """Update enhanced cloud cards from snapshot."""
        endpoints = snapshot.get('endpoints', {})
        
        # Update NVIDIA card
        if 'nvidia' in endpoints and 'nvidia' in self.rows:
            ep = endpoints['nvidia']
            # Add cloud supervisor info to endpoint data
            if hasattr(self.controller, 'backend') and hasattr(self.controller.backend, 'cloud_supervisor'):
                cs = self.controller.backend.cloud_supervisor
                nvidia = cs.providers.get('nvidia')
                if nvidia:
                    ep['provider_state'] = nvidia.state.value
                    ep['designation'] = 'Active Supervisor' if cs.active_provider == 'nvidia' else 'Standby'
                    ep['cooldown_remaining'] = max(0, nvidia.cooldown_until - time.time())
                    ep['recovery_probes_passed'] = nvidia.recovery_probes_passed
                    ep['tasks_completed_fallback'] = nvidia.tasks_completed_during_fallback
                    ep['last_failure_reason'] = nvidia.last_failure_reason
                    ep['total_requests'] = nvidia.total_requests
                    ep['total_tokens'] = nvidia.total_tokens
                    ep['rate_limit_events'] = nvidia.rate_limit_events
                    ep['failover_events'] = nvidia.failover_events
            
            # Update card if it has update_from_snapshot
            card_widget = self.rows['nvidia'].get('card_widget')
            if card_widget and hasattr(card_widget, 'update_from_snapshot'):
                card_widget.update_from_snapshot(ep)
        
        # Update OpenAI card
        if 'openai' in endpoints and 'openai' in self.rows:
            ep = endpoints['openai']
            if hasattr(self.controller, 'backend') and hasattr(self.controller.backend, 'cloud_supervisor'):
                cs = self.controller.backend.cloud_supervisor
                openai = cs.providers.get('openai')
                if openai:
                    ep['provider_state'] = openai.state.value
                    ep['designation'] = 'Active Supervisor' if cs.active_provider == 'openai' else 'Standby'
                    ep['cooldown_remaining'] = max(0, openai.cooldown_until - time.time())
                    ep['recovery_probes_passed'] = openai.recovery_probes_passed
                    ep['tasks_completed_fallback'] = openai.tasks_completed_during_fallback
                    ep['last_failure_reason'] = openai.last_failure_reason
                    ep['total_requests'] = openai.total_requests
                    ep['total_tokens'] = openai.total_tokens
                    ep['rate_limit_events'] = openai.rate_limit_events
                    ep['failover_events'] = openai.failover_events
            
            card_widget = self.rows['openai'].get('card_widget')
            if card_widget and hasattr(card_widget, 'update_from_snapshot'):
                card_widget.update_from_snapshot(ep)

import time

class ServiceView(W.QWidget):
    """Service control view for managing endpoints."""
    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.integrated = False
        self.controls = {}
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(5, 1, 5, 2)
        layout.setSpacing(2)
        self.standalone = W.QWidget()
        box = W.QVBoxLayout(self.standalone)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        for key in ('nvidia', 'openai', 'i7', 'i9', 'gpu2', 'asus'):
            if key not in controller.registry.endpoints:
                continue
            line = W.QWidget()
            linebox = row(line)
            linebox.addWidget(W.QLabel(controller.registry.endpoints[key].name), 1)
            controls = EndpointControls(controller, key)
            linebox.addWidget(controls)
            self.controls[key] = controls
            box.addWidget(line)
        self.local = EndpointControls(controller, 'asus', models=True)
        box.addWidget(self.local)
        self.models = self.local.models
        layout.addWidget(self.standalone)
        self.notice = W.QLabel('Controls available in each endpoint row.')
        self.notice.setWordWrap(True)
        self.notice.setMinimumWidth(0)
        self.notice.setStyleSheet('color:#9ca9b9')
        layout.addWidget(self.notice)
    
    def set_integrated(self, integrated):
        self.integrated = integrated
        self.standalone.setVisible(not integrated)
    
    def refresh(self, snapshot):
        for key, controls in self.controls.items():
            if key in snapshot['endpoints']:
                controls.refresh(snapshot['endpoints'][key])
        self.local.refresh(snapshot['endpoints']['asus'])
        events = [e for items in snapshot['events'].values() for e in items if e.get('type', '').startswith('operation')]
        if events:
            last = max(events, key=lambda e: e['ts'])
            self.notice.setText(str(last.get('error', last.get('action', '') + ' ' + last.get('status', '')))[:180])


class ConsoleView(W.QWidget):
    """Console view for displaying events with live streaming, search, export, and filtering."""
    CHOICES = [
        ('Cloud OpenAI', 'cloud'),
        ('Lenovo i7', 'i7'),
        ('Lenovo i9', 'i9'),
        ('Lenovo GPU 2', 'gpu2'),
        ('ASUS GPT-OSS', 'gpt-oss:20b'),
        ('ASUS Gemma', 'gemma4:12b'),
        ('ASUS Devstral', 'devstral-small-2:24b'),
        ('ASUS · all models', 'asus'),
        ('Combined chronological', 'combined')
    ]
    
    def __init__(self, controller, endpoint=None):
        super().__init__()
        self.controller = controller
        self.last_revision = -1
        self.signature = None
        self.cleared = {}
        self._event_buffer = []  # Buffer for incoming events
        self._max_buffer = 5000
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(2)
        
        # Toolbar row 1: Endpoint selector, Kind filter, Pause, Export
        toolbar = W.QWidget()
        box = W.QGridLayout(toolbar)
        box.setContentsMargins(0, 0, 0, 0)
        self.selector = W.QComboBox()
        for label, key in self.CHOICES:
            self.selector.addItem(label, key)
        self.selector.setCurrentIndex(max(0, self.selector.findData(endpoint or 'combined')))
        box.addWidget(self.selector, 0, 0, 1, 3)
        self.kind = W.QComboBox()
        self.kind.addItems(['All events', 'Output', 'Tools / files', 'Tasks / validation', 'Errors / retries'])
        box.addWidget(self.kind, 1, 0)
        self.pause = W.QCheckBox('Pause')
        self.pause.setToolTip('Pause display; keep collecting events in background')
        box.addWidget(self.pause, 1, 1)
        self.export_btn = W.QPushButton('↓ Export')
        self.export_btn.setToolTip('Export visible events to CSV')
        self.export_btn.clicked.connect(self.export)
        box.addWidget(self.export_btn, 1, 2)
        layout.addWidget(toolbar)
        
        # Toolbar row 2: Search, Follow, Split, Clear, Filter reset
        search = W.QWidget()
        searchbox = row(search)
        searchbox.setContentsMargins(0, 0, 0, 0)
        self.filter = W.QLineEdit()
        self.filter.setPlaceholderText('Search events (regex supported)...')
        searchbox.addWidget(self.filter, 1)
        self.auto = W.QCheckBox('Follow')
        self.auto.setChecked(True)
        self.auto.setToolTip('Auto-scroll to new events')
        searchbox.addWidget(self.auto)
        self.split = W.QCheckBox('Split view')
        self.split.setToolTip('Show split view for side-by-side comparison')
        searchbox.addWidget(self.split)
        self.filter_reset = W.QPushButton('⟳ Reset')
        self.filter_reset.setToolTip('Reset all filters and search')
        self.filter_reset.clicked.connect(self.reset_filters)
        searchbox.addWidget(self.filter_reset)
        searchbox.addWidget(button('⌫', 'Clear this view; preserve shared event history', self.clear_view))
        layout.addWidget(search)
        
        # Output area
        self.output = W.QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(5000)
        self.output.setLineWrapMode(W.QPlainTextEdit.NoWrap)
        self.output.setMinimumHeight(100)
        layout.addWidget(self.output, 1)
        
        # Split view output
        self.other = W.QPlainTextEdit()
        self.other.setReadOnly(True)
        self.other.setMaximumBlockCount(5000)
        self.other.setLineWrapMode(W.QPlainTextEdit.NoWrap)
        self.other.hide()
        layout.addWidget(self.other, 1)
        self.split.toggled.connect(self.other.setVisible)
        
        # Connect signals
        for signal in (self.filter.textChanged, self.selector.currentIndexChanged, 
                       self.kind.currentIndexChanged, self.split.toggled, self.pause.toggled):
            signal.connect(self.invalidate)
        
        self.setMinimumHeight(150)
    
    def sizeHint(self):
        return C.QSize(420, 200)
    
    def invalidate(self, *args):
        self.last_revision = -1
        self.signature = None
    
    def clear_view(self):
        self.cleared[self.selector.currentData()] = time.time()
        self.invalidate()
        self.output.clear()
        self.other.clear()
    
    def reset_filters(self):
        """Reset all filters and search."""
        self.filter.clear()
        self.kind.setCurrentIndex(0)
        self.invalidate()
    
    def export(self):
        """Export visible events to CSV."""
        key = self.selector.currentData()
        events = self.selected_events(self.controller.state.snapshot(), key)
        
        # Apply current filters
        kind_filter = self.kind.currentText()
        if kind_filter != 'All events':
            events = self._filter_by_kind(events, kind_filter)
        
        text_filter = self.filter.text().lower()
        if text_filter:
            events = [e for e in events if text_filter in str(e).lower()]
        
        path, _ = W.QFileDialog.getSaveFileName(self, "Export Console", "console_export.csv", "CSV Files (*.csv)")
        if not path:
            return
        
        import csv
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Timestamp", "Endpoint", "Event Type", "Model", "Request ID", "Text"])
            for e in events:
                ts = e.get('ts', 0)
                if ts > 1e11:
                    ts = ts / 1000
                ts_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))
                writer.writerow([
                    ts_str,
                    e.get('endpoint', ''),
                    e.get('type', ''),
                    e.get('model', ''),
                    e.get('request', ''),
                    str(e.get('text', ''))[:500]
                ])
    
    def _filter_by_kind(self, events, kind_filter):
        """Filter events by kind category."""
        kind_map = {
            'Output': ['output_text', 'text'],
            'Tools / files': ['tool_use', 'file_read', 'file_write', 'file_edit'],
            'Tasks / validation': ['task', 'validation', 'schedule', 'dispatch', 'result', 'retry'],
            'Errors / retries': ['error', 'retry', 'failure', 'operation_error'],
        }
        if kind_filter not in kind_map:
            return events
        allowed_types = kind_map[kind_filter]
        return [e for e in events if e.get('type') in allowed_types]
    
    def selected_events(self, snapshot, key=None):
        key = key or self.selector.currentData()
        if key == 'combined':
            events = sorted((e for v in snapshot['events'].values() for e in v), key=lambda e: e['ts'])[-5000:]
        elif key in snapshot.get('model_events', {}):
            events = snapshot['model_events'][key]
        else:
            events = snapshot['events'].get(key, [])
        return [e for e in events if e['ts'] > self.cleared.get(key, 0)]
    
    def format_events(self, events):
        lines = []
        for e in events:
            ts = e.get('ts', 0)
            if ts > 1e11:
                ts = ts / 1000
            ts_str = time.strftime('%H:%M:%S', time.localtime(ts))
            endpoint = e.get('endpoint', '')
            event_type = e.get('type', '')
            model = e.get('model', '')
            request = e.get('request', '')[:8] if e.get('request') else ''
            text = ''
            if event_type == 'output_text':
                text = e.get('text', '')
            elif event_type == 'tool_use':
                part = e.get('part', {})
                tool = part.get('tool', '')
                state = part.get('state', {})
                status = state.get('status', '')
                text = f"[tool:{tool}:{status}]"
            elif event_type in ('reasoning', 'reasoning_content', 'thinking'):
                continue  # Skip private reasoning
            elif 'text' in e:
                text = str(e.get('text', ''))[:300]
            else:
                text = str(e)[:300]
            
            if text:
                prefix = f"[{ts_str}] {endpoint}"
                if model:
                    prefix += f" ({model})"
                if request:
                    prefix += f" req:{request}"
                lines.append(f"{prefix} {event_type}: {text}")
        return lines
    
    def refresh(self, snapshot):
        """Update console view with new events from snapshot."""
        events = self.selected_events(snapshot)
        
        # Apply kind filter
        kind_filter = self.kind.currentText()
        if kind_filter != 'All events':
            events = self._filter_by_kind(events, kind_filter)
        
        # Apply text filter
        text_filter = self.filter.text().lower()
        if text_filter:
            events = [e for e in events if text_filter in str(e).lower()]
        
        # Format and display
        if not self.pause.isChecked():
            lines = self.format_events(events[-200:])  # Show last 200 events
            if lines:
                # Check if we need to scroll
                scrollbar = self.output.verticalScrollBar()
                at_bottom = scrollbar.value() >= scrollbar.maximum() - 10
                
                self.output.appendPlainText('\n'.join(lines))
                
                # Keep output manageable
                while self.output.blockCount() > 5000:
                    cursor = self.output.textCursor()
                    cursor.movePosition(cursor.Start)
                    cursor.select(cursor.LineUnderCursor)
                    cursor.removeSelectedText()
                    cursor.deleteChar()
                
                # Auto-scroll if at bottom
                if at_bottom and self.auto.isChecked():
                    scrollbar.setValue(scrollbar.maximum())
        
        # Also update split view if visible
        if self.split.isChecked() and self.other.isVisible():
            # Show filtered/alternative view in split
            pass


class GraphView(W.QWidget):
    """Simple graph view for work patterns."""
    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.render_count = 0
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(W.QLabel('Work Pattern Graph'))

    def refresh(self, snapshot):
        self.render_count += 1


class ActivityView(W.QWidget):
    """Activity view with 6 graph modes for fleet visualization."""
    
    GRAPH_MODES = [
        ('Engagement Timeline', 'timeline'),
        ('Token Generation Rate', 'token_rate'),
        ('Context Utilization', 'context_util'),
        ('Worker Engagement', 'worker_engagement'),
        ('Hardware Utilization', 'hardware'),
        ('Fleet Performance', 'fleet'),
    ]
    
    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.render_count = 0
        self.current_mode = 'timeline'
        self._sample_history = []  # Rolling history of samples
        self._max_history = 7200  # 2 hours at 1s intervals
        
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(4)
        
        # Mode selector toolbar
        toolbar = W.QWidget()
        tbox = W.QHBoxLayout(toolbar)
        tbox.setContentsMargins(0, 0, 0, 0)
        
        self.mode_selector = W.QComboBox()
        for label, mode in self.GRAPH_MODES:
            self.mode_selector.addItem(label, mode)
        self.mode_selector.currentIndexChanged.connect(self._on_mode_changed)
        tbox.addWidget(W.QLabel('Mode:'))
        tbox.addWidget(self.mode_selector)
        
        # Time range selector
        self.time_range = W.QComboBox()
        self.time_range.addItems(['60s', '5m', '15m', '1h', 'Full Run'])
        self.time_range.setCurrentText('5m')
        self.time_range.currentTextChanged.connect(self._on_time_range_changed)
        tbox.addWidget(W.QLabel('Range:'))
        tbox.addWidget(self.time_range)
        
        # Live/Replay toggle
        self.live_toggle = W.QCheckBox('Live')
        self.live_toggle.setChecked(True)
        self.live_toggle.toggled.connect(self._on_live_toggled)
        tbox.addWidget(self.live_toggle)
        
        # Pause button
        self.pause_btn = W.QPushButton('⏸ Pause')
        self.pause_btn.setCheckable(True)
        self.pause_btn.toggled.connect(self._on_pause_toggled)
        tbox.addWidget(self.pause_btn)
        
        # Colors for each endpoint
        self.endpoint_colors = {
            'nvidia': '#91CF42',
            'openai': '#A78BFA',
            'asus': '#22B994',
            'i7': '#3999EC',
            'i9': '#E8A23B',
            'gpu2': '#6C5CE7',
        }
        
        # Endpoint visibility
        self.visibility_btn = W.QPushButton('👁 Visibility')
        self.visibility_btn.setMenu(self._create_visibility_menu())
        tbox.addWidget(self.visibility_btn)
        
        # Export button
        self.export_btn = W.QPushButton('📥 Export')
        self.export_btn.clicked.connect(self._export_data)
        tbox.addWidget(self.export_btn)
        
        tbox.addStretch()
        layout.addWidget(toolbar)
        
        # Plot area using pyqtgraph
        import pyqtgraph as pg
        self.plot_widget = pg.PlotWidget()
        self.plot_widget.setBackground('#121820')
        self.plot_widget.showGrid(x=True, y=True, alpha=0.3)
        self.plot_widget.setLabel('left', 'Value')
        self.plot_widget.setLabel('bottom', 'Time')
        self.plot_widget.getAxis('left').setTextPen('#E2E8F0')
        self.plot_widget.getAxis('bottom').setTextPen('#E2E8F0')
        self.plot_widget.getAxis('left').setPen('#354353')
        self.plot_widget.getAxis('bottom').setPen('#354353')
        layout.addWidget(self.plot_widget, 1)
        
        # Legend
        self.legend = pg.LegendItem(offset=(10, 10))
        self.legend.setParentItem(self.plot_widget.plotItem)
        
        # Visible endpoints
        self.visible_endpoints = set(self.endpoint_colors.keys())
        
        # Data series storage
        self.series = {}
        
        # Timer for live updates
        self._update_timer = C.QTimer(self)
        self._update_timer.timeout.connect(self._update_plot)
        self._update_timer.start(1000)
    
    def _create_visibility_menu(self):
        menu = W.QMenu(self)
        for endpoint, color in self.endpoint_colors.items():
            action = menu.addAction(f"● {endpoint}")
            action.setCheckable(True)
            action.setChecked(True)
            action.setData(endpoint)
            action.toggled.connect(lambda checked, ep=endpoint: self._toggle_endpoint(ep, checked))
        return menu
    
    def _toggle_endpoint(self, endpoint: str, visible: bool):
        if visible:
            self.visible_endpoints.add(endpoint)
        else:
            self.visible_endpoints.discard(endpoint)
        self._update_plot()
    
    def _on_mode_changed(self, index):
        self.current_mode = self.mode_selector.itemData(index)
        self._rebuild_plot()
    
    def _on_time_range_changed(self, text):
        self._update_plot()
    
    def _on_live_toggled(self, checked):
        if checked:
            self._update_timer.start(1000)
        else:
            self._update_timer.stop()
    
    def _on_pause_toggled(self, checked):
        self.pause_btn.setText('▶ Resume' if checked else '⏸ Pause')
        if checked:
            self._update_timer.stop()
        else:
            self._update_timer.start(1000)
    
    def _rebuild_plot(self):
        """Rebuild plot for current mode."""
        self.plot_widget.clear()
        self.legend.clear()
        self.series.clear()
        
        # Configure axes based on mode
        if self.current_mode == 'timeline':
            self.plot_widget.setLabel('left', 'Endpoint')
            self.plot_widget.setLabel('bottom', 'Time')
            self.plot_widget.getAxis('left').setTicks([[(i, ep) for i, ep in enumerate(self.endpoint_colors.keys())]])
        elif self.current_mode == 'token_rate':
            self.plot_widget.setLabel('left', 'Tokens/sec')
            self.plot_widget.setLabel('bottom', 'Time')
        elif self.current_mode == 'context_util':
            self.plot_widget.setLabel('left', 'Context Utilization (%)')
            self.plot_widget.setLabel('bottom', 'Time')
            self.plot_widget.setYRange(0, 100)
        elif self.current_mode == 'worker_engagement':
            self.plot_widget.setLabel('left', 'Engagement (%)')
            self.plot_widget.setLabel('bottom', 'Time')
            self.plot_widget.setYRange(0, 100)
        elif self.current_mode == 'hardware':
            self.plot_widget.setLabel('left', 'Utilization (%)')
            self.plot_widget.setLabel('bottom', 'Time')
            self.plot_widget.setYRange(0, 100)
        elif self.current_mode == 'fleet':
            self.plot_widget.setLabel('left', 'Count / Throughput')
            self.plot_widget.setLabel('bottom', 'Time')
    
    def _get_time_range_seconds(self) -> int:
        text = self.time_range.currentText()
        if text == '60s':
            return 60
        elif text == '5m':
            return 300
        elif text == '15m':
            return 900
        elif text == '1h':
            return 3600
        else:
            return 86400  # Full run
    
    def _filter_history(self, max_age: int):
        """Filter history to time range."""
        now = time.time()
        cutoff = now - max_age
        self._sample_history = [s for s in self._sample_history if s.get('ts', 0) >= cutoff]
    
    def _update_plot(self):
        """Update plot with current data."""
        if self.pause_btn.isChecked():
            return
        
        snapshot = self.controller.state.snapshot()
        samples = snapshot.get('samples', [])
        
        if not samples:
            return
        
        # Add new samples to history
        for sample in samples:
            self._sample_history.append(sample)
        
        # Trim history
        if len(self._sample_history) > self._max_history:
            self._sample_history = self._sample_history[-self._max_history:]
        
        # Filter by time range
        max_age = self._get_time_range_seconds()
        self._filter_history(max_age)
        
        if not self._sample_history:
            return
        
        # Rebuild plot if needed
        if not self.series:
            self._rebuild_plot()
        
        # Plot based on mode
        if self.current_mode == 'timeline':
            self._plot_timeline()
        elif self.current_mode == 'token_rate':
            self._plot_token_rate()
        elif self.current_mode == 'context_util':
            self._plot_context_util()
        elif self.current_mode == 'worker_engagement':
            self._plot_worker_engagement()
        elif self.current_mode == 'hardware':
            self._plot_hardware()
        elif self.current_mode == 'fleet':
            self._plot_fleet()
        
        self.render_count += 1
    
    def _plot_timeline(self):
        """Plot engagement timeline with state intervals."""
        # Group samples by endpoint
        endpoint_data = {}
        for sample in self._sample_history:
            ep = sample.get('endpoint')
            if ep not in self.visible_endpoints:
                continue
            if ep not in endpoint_data:
                endpoint_data[ep] = []
            endpoint_data[ep].append(sample)
        
        y_positions = {ep: i for i, ep in enumerate(self.endpoint_colors.keys())}
        
        for ep, samples in endpoint_data.items():
            if ep not in self.visible_endpoints:
                continue
            y = y_positions.get(ep, 0)
            color = self.endpoint_colors.get(ep, '#FFFFFF')
            
            # Plot engagement as horizontal bars
            for sample in samples[-200:]:  # Limit points
                engagement = sample.get('engagement')
                if engagement is not None:
                    x = sample.get('ts', 0)
                    # Map engagement to height
                    height = engagement / 100.0 * 0.8
                    bar = pg.BarGraphItem(x=[x], height=[height], width=1, y=y + 0.1, brush=color)
                    self.plot_widget.addItem(bar)
    
    def _plot_token_rate(self):
        """Plot token generation rate over time."""
        endpoint_data = {}
        for sample in self._sample_history:
            ep = sample.get('endpoint')
            if ep not in self.visible_endpoints:
                continue
            rate = sample.get('rate')
            if rate is not None:
                if ep not in endpoint_data:
                    endpoint_data[ep] = []
                endpoint_data[ep].append((sample.get('ts', 0), rate))
        
        for ep, points in endpoint_data.items():
            if ep not in self.visible_endpoints:
                continue
            if len(points) < 2:
                continue
            x, y = zip(*points[-500:])
            color = self.endpoint_colors.get(ep, '#FFFFFF')
            pen = pg.mkPen(color, width=2)
            curve = self.plot_widget.plot(x, y, pen=pen, name=ep)
            self.series[ep] = curve
    
    def _plot_context_util(self):
        """Plot context utilization over time."""
        endpoint_data = {}
        for sample in self._sample_history:
            ep = sample.get('endpoint')
            if ep not in self.visible_endpoints:
                continue
            util = sample.get('context')
            if util is not None:
                if ep not in endpoint_data:
                    endpoint_data[ep] = []
                endpoint_data[ep].append((sample.get('ts', 0), util))
        
        for ep, points in endpoint_data.items():
            if ep not in self.visible_endpoints:
                continue
            if len(points) < 2:
                continue
            x, y = zip(*points[-500:])
            color = self.endpoint_colors.get(ep, '#FFFFFF')
            pen = pg.mkPen(color, width=2)
            curve = self.plot_widget.plot(x, y, pen=pen, name=ep)
            self.series[ep] = curve
    
    def _plot_worker_engagement(self):
        """Plot worker engagement over time."""
        endpoint_data = {}
        for sample in self._sample_history:
            ep = sample.get('endpoint')
            if ep not in self.visible_endpoints:
                continue
            engagement = sample.get('engagement')
            if engagement is not None:
                if ep not in endpoint_data:
                    endpoint_data[ep] = []
                endpoint_data[ep].append((sample.get('ts', 0), engagement))
        
        for ep, points in endpoint_data.items():
            if ep not in self.visible_endpoints:
                continue
            if len(points) < 2:
                continue
            x, y = zip(*points[-500:])
            color = self.endpoint_colors.get(ep, '#FFFFFF')
            pen = pg.mkPen(color, width=2)
            curve = self.plot_widget.plot(x, y, pen=pen, name=ep)
            self.series[ep] = curve
    
    def _plot_hardware(self):
        """Plot hardware utilization (CPU/GPU/RAM/VRAM)."""
        # Group by endpoint and metric
        metrics = {}
        for sample in self._sample_history:
            ep = sample.get('endpoint')
            if ep not in self.visible_endpoints:
                continue
            for metric in ('cpu', 'gpu'):
                val = sample.get(metric)
                if val is not None:
                    key = f"{ep}.{metric}"
                    if key not in metrics:
                        metrics[key] = []
                    metrics[key].append((sample.get('ts', 0), val))
        
        for key, points in metrics.items():
            if len(points) < 2:
                continue
            x, y = zip(*points[-500:])
            ep, metric = key.split('.', 1)
            base_color = self.endpoint_colors.get(ep, '#FFFFFF')
            # Different style for different metrics
            pen = pg.mkPen(base_color, width=2, style=C.Qt.SolidLine if metric == 'cpu' else C.Qt.DashLine)
            curve = self.plot_widget.plot(x, y, pen=pen, name=f"{ep}.{metric}")
            self.series[key] = curve
    
    def _plot_fleet(self):
        """Plot fleet performance metrics."""
        # Aggregate fleet metrics
        fleet_data = {
            'active_workers': [],
            'concurrent_generating': [],
            'aggregate_throughput': [],
            'accepted_tasks': [],
            'failed_tasks': [],
        }
        
        for sample in self._sample_history:
            ts = sample.get('ts', 0)
            ep = sample.get('endpoint')
            if ep not in self.visible_endpoints:
                continue
            
            # This would need aggregated data from the projection
            # For now, plot individual contributions
            engagement = sample.get('engagement')
            rate = sample.get('rate')
            if engagement is not None:
                fleet_data['active_workers'].append((ts, 1 if engagement > 0 else 0))
            if rate is not None:
                fleet_data['concurrent_generating'].append((ts, 1 if rate > 0 else 0))
                fleet_data['aggregate_throughput'].append((ts, rate))
        
        for metric, points in fleet_data.items():
            if len(points) < 2:
                continue
            x, y = zip(*points[-500:])
            pen = pg.mkPen('#6ddac1', width=2)
            curve = self.plot_widget.plot(x, y, pen=pen, name=metric)
            self.series[metric] = curve
    
    def _export_data(self):
        """Export current plot data to CSV."""
        path, _ = W.QFileDialog.getSaveFileName(self, "Export Activity Data", "activity_export.csv", "CSV Files (*.csv)")
        if not path:
            return
        
        import csv
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Timestamp", "Endpoint", "Metric", "Value"])
            for sample in self._sample_history:
                ts = sample.get('ts', 0)
                if ts > 1e11:
                    ts = ts / 1000
                ts_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))
                ep = sample.get('endpoint', '')
                for key, val in sample.items():
                    if key not in ('ts', 'endpoint') and val is not None:
                        writer.writerow([ts_str, ep, key, val])
    
    def refresh(self, snapshot):
        """Public refresh method."""
        self._update_plot()
        self.render_count += 1
    
    def sizeHint(self):
        return C.QSize(420, 300)


class WindowManager(C.QObject):
    """Legacy window manager for backward compatibility."""
    def __init__(self, controller, views, config, path):
        super().__init__()
        self.controller = controller
        self.config = config
        self.groups = []
        self.wayland = W.QApplication.platformName().startswith('wayland')
        # Minimal implementation for compatibility


def duration(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f'{minutes:02}:{seconds:02}'

class Header(W.QWidget):
    def mousePressEvent(self, e):
        if e.button() == C.Qt.LeftButton:
            self.window().windowHandle().startSystemMove()

class UnifiedWindow(W.QWidget):
    def __init__(self, manager):
        super().__init__(None, C.Qt.Window | C.Qt.FramelessWindowHint)
        self.manager = manager
        self.collapsed = False
        self.pinned = False
        self.nav_buttons = []
        self.setAttribute(C.Qt.WA_TranslucentBackground)
        self.setWindowTitle('LLM Control Center')
        self.setMinimumWidth(420)
        outer = W.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        surface = W.QFrame()
        surface.setObjectName('surface')
        outer.addWidget(surface)
        box = W.QVBoxLayout(surface)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(8)
        header = Header()
        line = W.QHBoxLayout(header)
        line.setContentsMargins(0, 0, 0, 0)
        self.title = W.QLabel('LLM Control Center')
        self.title.setAttribute(C.Qt.WA_TransparentForMouseEvents)
        self.title.setStyleSheet('font-size:15px;font-weight:500')
        line.addWidget(self.title, 1)
        line.addWidget(button('⌖', 'Always on top', self.pin))
        line.addWidget(button('−', 'Collapse or expand', self.toggle))
        box.addWidget(header)
        self.body = W.QWidget()
        body = W.QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        box.addWidget(self.body, 1)
        # Manager selector
        self.manager_selector = W.QComboBox()
        self.manager_selector.addItems(['OpenAI GPT', 'NVIDIA Nemotron'])
        self.manager_selector.setToolTip('Select main manager for orchestration')
        self.manager_selector.currentIndexChanged.connect(self._on_manager_changed)
        manager_layout = W.QHBoxLayout()
        manager_layout.addWidget(W.QLabel('Main Manager:'))
        manager_layout.addWidget(self.manager_selector, 1)
        # Navigation
        nav = W.QHBoxLayout()
        for i, name in enumerate(('Status', 'Workflow', 'Console', 'Activity')):
            b = button(name, name, lambda checked=False, n=i: self.select(n))
            b.setCheckable(True)
            b.setObjectName('segment')
            nav.addWidget(b, 1)
            self.nav_buttons.append(b)
        # Stack for four views
        self.stack = W.QStackedWidget()
        body = W.QVBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(8)
        body.addLayout(manager_layout)
        body.addLayout(nav)
        self.stack = W.QStackedWidget()
        body.addWidget(self.stack, 1)
        c = manager.controller
        for name in ('Status', WORKFLOW, 'Workflow Console', 'Activity'):
            scroll = W.QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(W.QFrame.NoFrame)
            scroll.viewport().setAutoFillBackground(False)
            scroll.setHorizontalScrollBarPolicy(C.Qt.ScrollBarAlwaysOff)
            if name == WORKFLOW:
                view = Workflow(c)
                c.views[name] = view
            else:
                view = c.views[name]
            scroll.setWidget(view)
            view.setAutoFillBackground(False)
            self.stack.addWidget(scroll)
        # Hide detach buttons in Workflow Console
        for b in c.views['Workflow Console'].findChildren(W.QToolButton):
            if 'Detach' in b.toolTip():
                b.hide()
        status = c.views['Status']
        # Setup Status view with five cards using status_cards module
        # Clear existing layout
        while status.layout().count():
            item = status.layout().takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        # Add five cards in order using status_cards module
        cards = create_primary_cards()
        for card in cards:
            status.layout().addWidget(card)
        status.layout().addStretch()
        status.setMinimumWidth(0)
        c.views['Service Control'].hide()
        for key, r in status.rows.items():
            card = r['name'].parentWidget().parentWidget()
            card.setObjectName('card')
            card.setAttribute(C.Qt.WA_StyledBackground)
            card.layout().setContentsMargins(9, 8, 9, 8)
            r['bar'].setStyleSheet('QProgressBar::chunk { background:' + COLORS[key] + '; }')
        self.grip = W.QSizeGrip(self)
        self.grip.setFixedHeight(9)
        box.addWidget(self.grip, 0, C.Qt.AlignRight)
        self.resize(440, 760)
        self.select(0)

    @property
    def buttons(self):
        return self.nav_buttons

    def _on_manager_changed(self, index):
        model = 'openai/gpt-6.2-sol' if index == 0 else 'nvidia/nvidia/nemotron-3-ultra-550b-a55b'
        import json
        config_path = Path('opencode.json')
        if config_path.exists():
            config = json.loads(config_path.read_text())
            config['model'] = model
            config_path.write_text(json.dumps(config, indent=2))
        self.manager.save_later()

    def select(self, i):
        self.stack.setCurrentIndex(i)
        for j, b in enumerate(self.nav_buttons):
            b.setChecked(i == j)
        self.title.setText(('LLM Control Center', 'Orchestration Workflow', 'Workflow Console', 'Fleet Activity')[i])
        self.manager.save_later()

    def toggle(self):
        if not self.collapsed:
            self.expanded = self.size()
            self.body.hide()
            self.grip.hide()
            self.setFixedHeight(38)
        else:
            self.setMinimumHeight(0)
            self.setMaximumHeight(16777215)
            self.body.show()
            self.grip.show()
            self.resize(self.expanded)
        self.collapsed = not self.collapsed
        self.manager.save_later()

    def pin(self):
        self.manager.save_later()
        self.pinned = not self.pinned
        self.setWindowFlag(C.Qt.WindowStaysOnTopHint, self.pinned)
        self.show()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.manager.save_later()

    def moveEvent(self, e):
        super().moveEvent(e)
        self.manager.save_later()

    def closeEvent(self, e):
        e.ignore()
        self.hide()

class Workflow(W.QWidget):
    def __init__(self, c):
        super().__init__()
        self.c = c
        from .workflow_view import WorkflowView
        self.engine = WorkflowView(c)
        self.engine.presentation = self
        self.engine.tick.stop()
        self.engine.tick.setInterval(500)
        self.engine.tick.start()
        box = W.QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(9)
        project = W.QWidget()
        project.setObjectName('card')
        project.setAttribute(C.Qt.WA_StyledBackground)
        p = W.QVBoxLayout(project)
        p.setContentsMargins(9, 9, 9, 9)
        p.addWidget(W.QLabel('Current project'))
        self.project = W.QLabel('Select a workflow')
        self.project.setStyleSheet('font-size:15px;font-weight:600')
        p.addWidget(self.project)
        clock = W.QHBoxLayout()
        clock.addWidget(W.QLabel('Elapsed'), 1)
        self.elapsed = W.QLabel('—')
        p.addLayout(clock)
        phases = W.QHBoxLayout()
        for b in self.engine.phases:
            b.setMinimumWidth(0)
            b.setMinimumHeight(40)
            phases.addWidget(b, 1)
        p.addLayout(phases)
        box.addWidget(project)
        heading = W.QHBoxLayout()
        heading.addWidget(W.QLabel('Parallel execution'), 1)
        self.slots = W.QLabel('0/4 slots active')
        self.slots.setStyleSheet('color:#22B994;background:#17352D;border-radius:9px;padding:3px;')
        heading.addWidget(self.slots)
        box.addLayout(heading)
        nav = W.QHBoxLayout()
        self.pages = W.QStackedWidget()
        self.tabs = []
        for i, n in enumerate(('Workers', 'Tasks', 'Timeline', 'Controls')):
            b = button(n, n, lambda checked=False, k=i: self.select_page(k))
            b.setObjectName('segment')
            b.setCheckable(True)
            nav.addWidget(b)
            self.tabs.append(b)
        box.addLayout(nav)
        box.addWidget(self.pages, 1)
        workers = W.QWidget()
        w = W.QVBoxLayout(workers)
        w.setContentsMargins(0, 0, 0, 0)
        w.setSpacing(8)
        self.cards = {}
        for key, name in [('asus', 'ASUS'), ('i7', 'Lenovo i7'), ('i9', 'Lenovo i9'), ('gpu2', 'Lenovo GPU 2')]:
            card = W.QWidget()
            card.setObjectName('card')
            card.setAttribute(C.Qt.WA_StyledBackground)
            v = W.QVBoxLayout(card)
            v.setContentsMargins(9, 10, 9, 10)
            card.mouseReleaseEvent = lambda e, k=key: self.engine.select('', k) if self.engine.p else None
            card.setCursor(C.Qt.PointingHandCursor)
            line = W.QHBoxLayout()
            title = W.QLabel('● ' + name)
            title.setStyleSheet('font-size:14px;font-weight:500')
            line.addWidget(title, 1)
            rate = W.QLabel('— t/s')
            rate.setStyleSheet('font-size:14px;color:' + COLORS[key])
            line.addWidget(rate)
            v.addLayout(line)
            model = W.QLabel('—')
            model.setObjectName('secondary')
            v.addWidget(model)
            label = W.QLabel('Awaiting assignment')
            label.setWordWrap(True)
            label.setMaximumHeight(36)
            label.setMinimumWidth(0)
            v.addWidget(label)
            bar = W.QProgressBar()
            bar.setRange(0, 1)
            bar.setValue(0)
            bar.setTextVisible(False)
            bar.setFixedHeight(4)
            bar.setStyleSheet('QProgressBar::chunk { background:' + COLORS[key] + '; }')
            v.addWidget(bar)
            elapsed = W.QLabel('Idle · elapsed —')
            elapsed.setObjectName('secondary')
            v.addWidget(elapsed)
            w.addWidget(card)
            self.cards[key] = (title, rate, model, label, bar, elapsed, name)
        w.addStretch()
        self.pages.addWidget(workers)
        tasks = W.QWidget()
        t = W.QVBoxLayout(tasks)
        t.setContentsMargins(0, 0, 0, 0)
        t.addWidget(self.engine.dag, 1)
        t.addWidget(self.engine.detail, 1)
        self.pages.addWidget(tasks)
        self.pages.addWidget(self.engine.chart)
        self.pages.addWidget(self.engine)
        self.engine.workers.show()
        self.engine.stats.show()
        self.engine.workers.setMinimumWidth(0)
        self.engine.controls()
        self.engine.info.setWordWrap(True)
        self.engine.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        self.pages.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Expanding)
        self.engine.setMinimumWidth(0)
        self.engine.layout().setSizeConstraint(W.QLayout.SetNoConstraint)
        self.engine.chart.setMinimumHeight(250)
        self.engine.dag.setMinimumHeight(200)
        box.addWidget(self.engine.info)
        self.select_page(0)
        self.last_projection = None

    def select_page(self, i):
        self.pages.setCurrentIndex(i)
        if hasattr(self.c, "manager"):
            self.c.manager.save_later()
        for n, b in enumerate(self.tabs):
            b.setChecked(n == i)

    def refresh(self, snapshot):
        self.engine.refresh(snapshot)
        p = self.engine.p
        if not p or p is self.last_projection:
            return
        self.last_projection = p
        self.project.setText(self.engine.records.folder.name)
        self.elapsed.setText(duration(max(0, p.now - (p.first or p.now))))
        self.slots.setText('%d/4 slots active' % sum(bool(v) for v in p.v.workers.values()))
        for i, b in enumerate(self.engine.phases, 1):
            state = p.v.phase.get(i, 'pending')
            mark = '✓' if state in ('complete', 'settled') else '○' if state == 'started' else '●'
            b.setText(mark + '\n' + ('Architecture', 'Decompose', 'Develop', 'Integrate', 'Verify')[i - 1])
            b.setStyleSheet('font-size:10px;background:' + ('#365578' if state == 'started' else '#263441'))
        for k, (title, rate, model, label, bar, elapsed, name) in self.cards.items():
            n = p.assignments.get(k, {})
            task = p.last.get(k)
            r = p.rates.get(k) if p.v.workers.get(k) else None
            title.setText('<span style="color:' + COLORS[k] + '">●</span> ' + name)
            rate.setText('%.1f t/s' % r if r is not None else '— t/s')
            model.setText(n.get('model', '—').split('/')[-1])
            label.setText(p.spec.get(task, {}).get('description', 'Awaiting assignment'))
            label.setToolTip(label.text())
            bar.setValue(int(n.get('status') == 'accepted'))
            bar.setToolTip('Accepted artifact' if n.get('status') == 'accepted' else 'Task completion percentage unavailable')
            elapsed.setText(n.get('status', 'idle').capitalize() + ' · elapsed ' + (duration(n.get('end', p.now) - n['start']) if 'start' in n else '—'))
    def busy(self):
        return self.engine.busy()

class UnifiedManager(C.QObject):
    def __init__(self, controller, views, config, path):
        super().__init__()
        self.controller = controller
        self.config = config
        self.path = Path(path).with_name('unified-layout.json')
        self.timer = C.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.save)
        self.groups = []
        window = UnifiedWindow(self)
        self.groups = [window]
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text())
            else:
                old = json.loads(Path(path).read_text())
                g = old['groups'][0]
                data = dict(size=g['geometry'][2:], position=g['geometry'][:2], view=0)
            width, height = data['size']
            window.resize(max(420, min(900, int(width))), max(520, min(1200, int(height))))
            window.select(max(0, min(3, int(data['view']))))
            if not self.wayland:
                window.move(*data.get('position', [60, 60]))
            if data.get('pinned'):
                window.pin()
            if data.get('collapsed'):
                window.toggle()
            if data.get('run'):
                engine = controller.views[WORKFLOW].engine
                engine.policy.setCurrentText(data.get('policy', 'parallel'))
                engine.attach(Path(data['run']))
            controller.views[WORKFLOW].select_page(data.get('workflow_view', 0))
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            pass
        window.show()

    def save_later(self):
        self.timer.start(500)

    def save(self):
        if not self.groups:
            return
        w = self.groups[0]
        size = w.expanded if w.collapsed else w.size()
        self.path.parent.mkdir(exist_ok=True, parents=True)
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(dict(
            size=[size.width(), size.height()],
            position=[w.x(), w.y()],
            view=w.stack.currentIndex(),
            collapsed=w.collapsed,
            pinned=w.pinned,
            workflow_view=controller.views[WORKFLOW].pages.currentIndex(),
            run=str(controller.views[WORKFLOW].engine.records.folder) if controller.views[WORKFLOW].engine.records else None,
            policy=controller.views[WORKFLOW].engine.policy.currentText()
        )))
        temp.replace(self.path)

    def show_all(self):
        self.groups[0].show()
        self.groups[0].raise_()

    def workflow(self):
        self.groups[0].select(1)
        self.show_all()
        return controller.views[WORKFLOW].engine

    def restore_default(self):
        self.groups[0].resize(440, 760)
        self.groups[0].select(0)