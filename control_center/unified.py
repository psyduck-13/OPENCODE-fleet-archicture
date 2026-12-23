"""Single portrait presentation over the existing shared controller."""
import json
from pathlib import Path
from PySide6 import QtCore as C, QtGui as G, QtWidgets as W
from .core import WORKFLOW
from .gui import button, COLORS

STYLE = '''
QWidget { color:#E2E8F0; font-family:Ubuntu Sans; font-size:12px; }
QToolButton#segment { background:transparent; color:#A6B1BF; }
QToolButton#segment:checked { background:#263441; color:#E2E8F0; }
QLabel#secondary { color:#A6B1BF; }
QFrame#surface { background:#10151D; border-radius:18px; }
QWidget#card { background:#1C2732; border-radius:11px; }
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
        manager_widget = self._create_manager_selector()
        body.addWidget(manager_widget)
        # Navigation
        nav_widget = self._create_navigation()
        body.addWidget(nav_widget)
        # Stack for four views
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
        # Use base StatusView for layout manipulation; c.views['Status'] is the optimized wrapper
        status = c._base_views['Status']
        # Setup Status view with five cards using status_cards module
        # Clear existing layout
        while status.layout().count():
            item = status.layout().takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        # Add six cards in order using status_cards module
        from .status_cards import (
            create_primary_cards, 
            NVIDIACard, 
            OpenAICard, 
            ASUSCard, 
            I7Card, 
            I9Card, 
            GPU2Card,
            EndpointControls
        )
        cards = create_primary_cards()
        for card in cards:
            status.layout().addWidget(card)
            # Set controller reference for refresh buttons
            if hasattr(card, 'controller'):
                card.controller = c
        status.layout().addStretch()
        status.setMinimumWidth(0)
        c.views['Service Control'].hide()
        # Populate rows dictionary for backward compatibility with tests
        # Map new cards to expected endpoint keys
        status.rows = {}
        for i, card in enumerate(cards):
            if isinstance(card, NVIDIACard):
                key = 'nvidia'
            elif isinstance(card, OpenAICard):
                key = 'openai'
            elif isinstance(card, ASUSCard):
                key = 'asus'
            elif isinstance(card, I7Card):
                key = 'i7'
            elif isinstance(card, I9Card):
                key = 'i9'
            elif isinstance(card, GPU2Card):
                key = 'gpu2'
            else:
                key = 'cloud'
            # Create compatible row structure with proper EndpointControls
            from .gui import EndpointControls as GuiEndpointControls
            status.rows[key] = {
                'name': card.title_lbl if hasattr(card, 'title_lbl') else card,
                'bar': card.progress_bar,
                'controls': GuiEndpointControls(c, key),
                'card': card,  # Reference to card for optimized updates
            }
            card.setObjectName('card')
            card.setAttribute(C.Qt.WA_StyledBackground)
            card.layout().setContentsMargins(9, 8, 9, 8)
            card.progress_bar.setStyleSheet('QProgressBar::chunk { background:' + COLORS.get(key, '#22B994') + '; }')
        self.grip = W.QSizeGrip(self)
        self.grip.setFixedHeight(9)
        box.addWidget(self.grip, 0, C.Qt.AlignRight)
        self.resize(440, 760)
        self.select(0)

    def _create_manager_selector(self):
        widget = W.QWidget()
        layout = W.QHBoxLayout(widget)
        layout.addWidget(W.QLabel('Cloud Supervisor:'))
        self.manager_selector = W.QComboBox()
        self.manager_selector.addItems(['AUTO (NVIDIA → OpenAI)', 'NVIDIA Only', 'OpenAI Only'])
        self.manager_selector.setToolTip('AUTO: NVIDIA preferred, OpenAI fallback on rate limit/failure\nNVIDIA Only: Use NVIDIA exclusively\nOpenAI Only: Use OpenAI exclusively')
        self.manager_selector.currentIndexChanged.connect(self._on_manager_changed)
        layout.addWidget(self.manager_selector, 1)
        return widget

    def _create_navigation(self):
        widget = W.QWidget()
        layout = W.QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self.nav_buttons = []
        for i, name in enumerate(('Status', 'Workflow', 'Console', 'Activity')):
            b = button(name, name, lambda checked=False, n=i: self.select(n))
            b.setCheckable(True)
            b.setObjectName('segment')
            layout.addWidget(b, 1)
            self.nav_buttons.append(b)
        return widget

    @property
    def buttons(self):
        return self.nav_buttons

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
            if hasattr(self.manager.controller, 'backend') and hasattr(self.manager.controller.backend, 'cloud_supervisor'):
                mode = SupervisorMode(config['supervisor_mode'])
                self.manager.controller.backend.cloud_supervisor.set_mode(mode)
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
        self.wayland = W.QApplication.platformName().startswith('wayland')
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
            workflow_view=self.controller.views[WORKFLOW].pages.currentIndex(),
            run=str(self.controller.views[WORKFLOW].engine.records.folder) if self.controller.views[WORKFLOW].engine.records else None,
            policy=self.controller.views[WORKFLOW].engine.policy.currentText()
        )))
        temp.replace(self.path)

    def show_all(self):
        self.groups[0].show()
        self.groups[0].raise_()

    def workflow(self):
        self.groups[0].select(1)
        self.show_all()
        return self.controller.views[WORKFLOW].engine

    def restore_default(self):
        self.groups[0].resize(440, 760)
        self.groups[0].select(0)