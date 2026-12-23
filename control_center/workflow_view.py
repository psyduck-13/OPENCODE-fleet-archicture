"""Qt view over a V4 campaign. Only the owned process can receive control actions."""

from collections import Counter
from pathlib import Path
import json
import subprocess
import sys
import time
import uuid

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W
from .run_records import Records, PHASES, SLOTS, POLICIES, LANES, COLORS
from .gui import button, row

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "orchestrator-v4-runs"
NAME = "Orchestration Workflow"
ACCENT = "#6ddac1"
MUTED = "#9dacbf"
TRACK = {
    "process": "#3b5678",
    "request": "#3786ce",
    "queue": "#8a75be",
    "native": ACCENT,
    "validation": "#e6b953",
    "integration": "#e6b953",
    "tool": "#b988df",
    "retry": "#f39862",
    "accepted": "#69da96",
    "failed": "#ef7c81",
    "cancelled": "#969fae",
    "loading": "#ccb269",
}


def stamp(t):
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "—"


class Canvas(W.QGraphicsView):
    picked = C.Signal(str, str)

    def __init__(self):
        super().__init__()
        self.setScene(W.QGraphicsScene(self))
        self.setBackgroundBrush(G.QColor("#121820"))
        self.setAlignment(C.Qt.AlignLeft | C.Qt.AlignTop)
        self.setDragMode(W.QGraphicsView.ScrollHandDrag)
        self.setRenderHint(G.QPainter.Antialiasing)
        self.setMinimumSize(135, 95)

    def wheelEvent(self, event):
        if event.modifiers() & C.Qt.ControlModifier:
            factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
            if 0.3 < self.transform().m11() * factor < 4:
                self.scale(factor, factor)
        else:
            super().wheelEvent(event)

    def mouseReleaseEvent(self, event):
        item = self.itemAt(event.pos())
        super().mouseReleaseEvent(event)
        if item and item.data(0):
            self.picked.emit(*item.data(0))

    def label(self, x, y, text, color=MUTED, bold=False):
        font = G.QFont("Sans")
        font.setPixelSize(11)
        font.setBold(bold)
        item = self.scene().addSimpleText(text, font)
        item.setBrush(G.QColor(color))
        item.setPos(x, y)
        return item

    def graph(self, p, selected):
        scene = self.scene()
        scene.clear()
        counts = Counter()
        positions = {}
        for name in p.order:
            col = p.depth[name]
            positions[name] = (10 + col * 221, 8 + counts[col] * 102)
            counts[col] += 1
        for name, (x, y) in positions.items():
            for dep in p.spec[name]["dependencies"]:
                a, b = positions[dep]
                color = "#f3c571" if dep in p.critical and name in p.critical else "#6e829d"
                path = G.QPainterPath(C.QPointF(a + 197, b + 45))
                path.cubicTo(a + 215, b + 45, x - 18, y + 45, x - 5, y + 45)
                scene.addPath(path, G.QPen(G.QColor(color), 1.6))
                scene.addPolygon(
                    G.QPolygonF(
                        [C.QPointF(x - 7, y + 41), C.QPointF(x, y + 45), C.QPointF(x - 7, y + 49)]
                    ),
                    G.QPen(C.Qt.NoPen),
                    G.QColor(color),
                )
        for name, (x, y) in positions.items():
            n = p.nodes[name]
            spec = p.spec[name]
            color = COLORS[n["status"]]
            border = "#ffffff" if name == selected else "#f3c571" if name in p.critical else "#38475c"
            items = [scene.addRect(x, y, 197, 91, G.QPen(G.QColor(border), 1.5), G.QColor("#1d2834"))]
            seconds = (n.get("end", p.now) - n["start"]) if "start" in n else None
            lines = [
                (name + "   ·   " + n["status"].upper(), color),
                (spec["description"].splitlines()[0], "#dae4ee"),
                (n.get("slot", "—") + "   " + n.get("model", "unassigned").split("/")[-1], MUTED),
                ("Needs  " + (", ".join(spec["dependencies"]) or "none"), MUTED),
                (
                    ("%.1fs" % seconds if seconds is not None else "—")
                    + f"   ·   test {n['check']}   ·   retries {max(0, n['attempt'] - 1)}",
                    MUTED,
                ),
            ]
            for i, (label, ink) in enumerate(lines):
                item = self.label(x + 7, y + 5 + i * 16, label, ink, i == 0)
                item.setText(G.QFontMetrics(item.font()).elidedText(label, C.Qt.ElideRight, 184))
                items.append(item)
            for item in items:
                item.setData(0, (name, ""))
                item.setToolTip("\n".join(l for l, _ in lines))
        if not positions:
            self.label(12, 12, "Waiting for a validated task graph")
        scene.setSceneRect(scene.itemsBoundingRect().adjusted(-5, -4, 6, 6))

    def timeline(self, p):
        scene = self.scene()
        scene.clear()
        if not p.first:
            return
        width = max(470, self.viewport().width() - 166)
        scale = width / max(0.01, p.now - p.first)
        for i, title in enumerate(LANES):
            y = 20 + i * 21
            scene.addRect(
                0, y, width + 124, 20, G.QPen(C.Qt.NoPen), G.QColor("#1e2936" if i % 2 else "#19222d")
            )
            self.label(5, y + 3, title)
        for tick in range(5):
            x = 122 + tick * width / 4
            self.label(x - 24, 1, stamp(p.first + (p.now - p.first) * tick / 4))
        for track, a, b, task, kind in sorted(
            p.bars, key=lambda z: z[4] in ("native", "tool", "accepted", "failed")
        ):
            x = 122 + max(0, a - p.first) * scale
            y = 23 + 21 * track
            if kind == "native":
                y += 11
            item = scene.addRect(
                x,
                y,
                max(3, (b - a) * scale),
                4 if kind == "native" else 8 if kind == "process" else 14,
                G.QPen(C.Qt.NoPen),
                G.QColor(TRACK.get(kind, "#a189df")),
            )
            item.setData(0, (task or "", ""))
            item.setToolTip(f"{task or LANES[track]} · {kind}\n{stamp(a)} – {stamp(b)} · {b - a:.3f}s")
        scene.setSceneRect(scene.itemsBoundingRect())


class WorkflowView(W.QWidget):
    def __init__(self, c):
        super().__init__()
        self.c = c
        self.files = {}
        self.child = self.records = self.p = self.future = None
        self.endpoints = {}
        self.cut = None
        self.selection = None
        self.playing = False
        self.last_render = None
        # Placeholder detail widget for backward compatibility with unified.py
        self.detail = W.QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("Pick a task, worker or timeline segment for details and synchronized console events.")
        base = W.QVBoxLayout(self)
        base.setContentsMargins(4, 3, 4, 3)
        base.setSpacing(4)

        def strip():
            w = W.QWidget()
            box = row(w)
            box.setContentsMargins(0, 0, 0, 0)
            base.addWidget(w)
            return box

        bar = strip()
        self.inputs = button("Inputs ▾", "Project, brief, manifest and validator", self.inputs_menu)
        bar.addWidget(self.inputs)
        self.policy = W.QComboBox()
        self.policy.addItems(POLICIES)
        self.policy.setToolTip(
            "Parallel rotates physical slots · sequential runs one task · adaptive uses V4 observations"
        )
        bar.addWidget(self.policy)
        self.start_button = button("Start", "New isolated V4 campaign", self.start)
        bar = strip()
        bar.addWidget(self.start_button)
        self.pause = button(
            "Pause", "Stop dispatch only, allowing active attempts to finish", self.toggle_pause
        )
        self.cancel = button("Cancel", "Signal V4 to stop safely and checkpoint", self.stop)
        bar.addWidget(self.pause)
        bar.addWidget(self.cancel)
        bar.addWidget(button("Run ▾", "Attach, replay, resume or correct", self.run_menu))
        self.info = W.QLabel("Choose Inputs to start, or Run to attach / replay")
        self.info.setMinimumWidth(0)
        self.info.setTextFormat(C.Qt.PlainText)
        self.info.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Fixed)
        base.addWidget(self.info)
        self.phases = []
        phasebar = strip()
        for i, label in enumerate(("Plan", "Tasks", "Build", "Integrate", "Review"), 1):
            btn = button(
                str(i) + " " + label, PHASES[i - 1], lambda checked=False, n=i: self.seek_phase(n)
            )
            btn.setSizePolicy(W.QSizePolicy.Expanding, W.QSizePolicy.Fixed)
            self.phases.append(btn)
            phasebar.addWidget(btn)
        self.stats = W.QLabel("Observed GUI-04 tok/s   i7 32.3   ·   i9 11.7   ·   ASUS 43.2")
        self.stats.setToolTip(
            "GUI-04 observations in tok/s · i7 32.3 · i9 11.7 · ASUS 43.2. Native windows count distinct samples with advances on all three engines."
        )
        self.stats.setWordWrap(True)
        base.addWidget(self.stats)
        self.workers = W.QTableWidget(4, 8)
        self.workers.setHorizontalHeaderLabels(
            [
                "Laptop",
                "Model",
                "Task / stage",
                "Start · elapsed",
                "Rate · context",
                "Done · check",
                "Fails · retries",
                "Queue",
            ]
        )
        self.workers.verticalHeader().hide()
        self.workers.verticalHeader().setDefaultSectionSize(22)
        self.workers.setFixedHeight(103)
        self.workers.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.workers.horizontalHeader().setSectionResizeMode(2, W.QHeaderView.Stretch)
        self.workers.horizontalHeader().setMinimumSectionSize(72)
        self.workers.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.workers.cellClicked.connect(lambda r, col: self.select("", SLOTS[r]))
        base.addWidget(self.workers)
        # Create tabbed interface for Tasks, Timeline, Controls
        self.tab_widget = W.QTabWidget()
        self.tab_widget.setTabPosition(W.QTabWidget.North)
        
        # Tasks tab - Task breakdown table
        self.tasks_tab = self._create_tasks_tab()
        self.tab_widget.addTab(self.tasks_tab, "Tasks")
        
        # Timeline tab - DAG + Timeline charts
        self.timeline_tab = self._create_timeline_tab()
        self.tab_widget.addTab(self.timeline_tab, "Timeline")
        
        # Controls tab - Workflow controls
        self.controls_tab = self._create_controls_tab()
        self.tab_widget.addTab(self.controls_tab, "Controls")
        
        base.addWidget(self.tab_widget, 3)
        
        self.tick = C.QTimer(self)
        self.tick.timeout.connect(self.poll)
        self.tick.start(250)
        self.next_read = 0
        self.controls()

    def sizeHint(self):
        return C.QSize(1020, 748)

    def note(self, message):
        self.info.setText(message)
        self.info.setToolTip(message)

    def inputs_menu(self):
        menu = W.QMenu(self)
        for key in ("project", "brief", "manifest", "validator", "architecture", "seed"):
            menu.addAction(
                key.title() + "   " + str(self.files.get(key, "…")),
                lambda checked=False, k=key: self.choose(k),
            )
        menu.addAction("Clear inputs", self.files.clear)
        menu.exec(G.QCursor.pos())

    def choose(self, key):
        path = (
            W.QFileDialog.getExistingDirectory(
                self, "Project directory" if key == "project" else "Seed files to send for cloud review"
            )
            if key in ("project", "seed")
            else W.QFileDialog.getOpenFileName(
                self, "Choose " + key, str(self.files.get("project", ROOT))
            )[0]
        )
        if path:
            self.files[key] = Path(path)
            self.note(str(path))

    def run_menu(self):
        menu = W.QMenu(self)
        for label, mode in [
            ("Attach to campaign", "attach"),
            ("Replay campaign", "replay"),
            ("Resume V4 checkpoint", "resume"),
        ]:
            menu.addAction(label, lambda checked=False, m=mode: self.open_folder(m)).setEnabled(
                not self.busy()
            )
        menu.addAction("Run one scoped correction cycle", self.correct).setEnabled(
            bool(
                not self.busy()
                and self.p
                and self.p.verification.get("corrective_tasks")
                and not (self.records.folder / "correction-parent").exists()
            )
        )
        menu.exec(G.QCursor.pos())

    def open_folder(self, mode):
        chosen = W.QFileDialog.getExistingDirectory(
            self, "Select V4 campaign or policy folder", str(RUNS)
        )
        if not chosen:
            return
        folder = Path(chosen)
        if folder.name in POLICIES and (folder.parent / "events.jsonl").exists():
            self.policy.setCurrentText(folder.name)
            folder = folder.parent
        elif (folder / "state.json").exists():
            self.policy.setCurrentText(
                json.loads((folder / "state.json").read_text()).get("policy", "adaptive")
            )
        else:
            policies = [k for k in POLICIES if (folder / k).is_dir()]
            if len(policies) == 1:
                self.policy.setCurrentText(policies[0])
        if mode == "resume":
            if (
                not (folder / self.policy.currentText() / "state.json").exists()
                and not (folder / "state.json").exists()
            ):
                self.note("Choose a campaign with a saved policy checkpoint")
                return
            origin = folder / "origin.json"
            project = Path(json.loads(origin.read_text())["project"]) if origin.exists() else folder
            self.launch(folder, {"project": project}, resume=True)
        else:
            self.attach(folder, mode == "replay")

    def busy(self):
        return self.child is not None and self.child.poll() is None

    def controls(self):
        active = self.busy()
        self.start_button.setEnabled(not active)
        self.pause.setEnabled(active)
        self.cancel.setEnabled(active)
        self.policy.setEnabled(not active)
        self.pause.setText("Resume" if active and self.gate.exists() else "Pause")

    def _create_tasks_tab(self) -> W.QWidget:
        """Create the Tasks tab with full task breakdown table."""
        tab = W.QWidget()
        layout = W.QVBoxLayout(tab)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        
        # Toolbar
        toolbar = W.QHBoxLayout()
        self.task_filter = W.QLineEdit()
        self.task_filter.setPlaceholderText("Filter tasks...")
        self.task_filter.textChanged.connect(self._filter_tasks)
        toolbar.addWidget(self.task_filter, 1)
        
        self.task_show_all = W.QCheckBox("Show completed")
        self.task_show_all.setChecked(True)
        self.task_show_all.toggled.connect(self._filter_tasks)
        toolbar.addWidget(self.task_show_all)
        
        self.task_export = W.QPushButton("Export CSV")
        self.task_export.clicked.connect(self._export_tasks)
        toolbar.addWidget(self.task_export)
        layout.addLayout(toolbar)
        
        # Task table
        self.task_table = W.QTableWidget()
        self.task_table.setColumnCount(12)
        self.task_table.setHorizontalHeaderLabels([
            "Task ID", "Title", "Description", "Assigned Worker", 
            "Dependencies", "Category", "Expected Artifacts",
            "State", "Start Time", "Completion Time", 
            "Retry Count", "Validation Result"
        ])
        self.task_table.verticalHeader().hide()
        self.task_table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.task_table.setSelectionMode(W.QAbstractItemView.SingleSelection)
        self.task_table.horizontalHeader().setStretchLastSection(True)
        self.task_table.horizontalHeader().setSectionResizeMode(W.QHeaderView.ResizeToContents)
        self.task_table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.task_table.cellDoubleClicked.connect(self._on_task_double_clicked)
        layout.addWidget(self.task_table)
        
        # Task detail panel
        self.task_detail = W.QPlainTextEdit()
        self.task_detail.setReadOnly(True)
        self.task_detail.setMaximumHeight(150)
        self.task_detail.setPlaceholderText("Select a task to see details...")
        layout.addWidget(self.task_detail)
        
        # Update detail reference to the task detail panel
        self.detail = self.task_detail
        
        return tab

    def _create_timeline_tab(self) -> W.QWidget:
        """Create the Timeline tab with DAG and timeline charts."""
        tab = W.QWidget()
        layout = W.QVBoxLayout(tab)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)
        
        # DAG canvas
        self.dag = Canvas()
        self.dag.picked.connect(self.select)
        layout.addWidget(self.dag, 2)
        
        # Timeline chart
        self.chart = Canvas()
        self.chart.picked.connect(self.select)
        layout.addWidget(self.chart, 1)
        
        # Key legend
        key = W.QLabel(
            "Gold · estimated critical chain    Cyan · ready    Blue · request    Mint · native progress    Ctrl+wheel · zoom    Drag · pan"
        )
        key.setWordWrap(True)
        key.setStyleSheet("color:#adbdcf")
        layout.addWidget(key)
        
        return tab

    def _create_controls_tab(self) -> W.QWidget:
        """Create the Controls tab with workflow control buttons."""
        tab = W.QWidget()
        layout = W.QVBoxLayout(tab)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)
        
        # Run controls group
        run_group = W.QGroupBox("Run Control")
        run_layout = W.QVBoxLayout(run_group)
        
        # Policy selector
        policy_layout = W.QHBoxLayout()
        policy_layout.addWidget(W.QLabel("Scheduling Policy:"))
        self.policy = W.QComboBox()
        self.policy.addItems(POLICIES)
        self.policy.setToolTip("Parallel rotates physical slots · sequential runs one task · adaptive uses V4 observations")
        policy_layout.addWidget(self.policy, 1)
        run_layout.addLayout(policy_layout)
        
        # Main control buttons
        btn_layout = W.QHBoxLayout()
        self.start_button = button("Start", "New isolated V4 campaign", self.start)
        btn_layout.addWidget(self.start_button)
        self.pause = button("Pause", "Stop dispatch only, allowing active attempts to finish", self.toggle_pause)
        btn_layout.addWidget(self.pause)
        self.cancel = button("Cancel", "Signal V4 to stop safely and checkpoint", self.stop)
        btn_layout.addWidget(self.cancel)
        run_layout.addLayout(btn_layout)
        
        # Additional controls
        extra_layout = W.QHBoxLayout()
        self.retry_failed = button("Retry Failed", "Retry all failed tasks", self._retry_failed)
        extra_layout.addWidget(self.retry_failed)
        self.refresh_run = button("Refresh", "Refresh run state", self._refresh_run)
        extra_layout.addWidget(self.refresh_run)
        run_layout.addLayout(extra_layout)
        
        layout.addWidget(run_group)
        
        # Run selection group
        select_group = W.QGroupBox("Run Selection")
        select_layout = W.QVBoxLayout(select_group)
        
        self.run_selector = W.QComboBox()
        self.run_selector.addItem("Current run", None)
        self.run_selector.currentIndexChanged.connect(self._on_run_selected)
        select_layout.addWidget(self.run_selector)
        
        run_btn_layout = W.QHBoxLayout()
        self.attach_btn = button("Attach", "Attach to existing campaign", lambda: self._run_action("attach"))
        run_btn_layout.addWidget(self.attach_btn)
        self.replay_btn = button("Replay", "Replay campaign", lambda: self._run_action("replay"))
        run_btn_layout.addWidget(self.replay_btn)
        self.resume_btn = button("Resume", "Resume from checkpoint", lambda: self._run_action("resume"))
        run_btn_layout.addWidget(self.resume_btn)
        select_layout.addLayout(run_btn_layout)
        
        layout.addWidget(select_group)
        
        # Playback controls (for replay)
        playback_group = W.QGroupBox("Playback")
        playback_layout = W.QHBoxLayout(playback_group)
        self.play = button("▶", "Play or pause journal replay", self.toggle_play)
        playback_layout.addWidget(self.play)
        self.slider = W.QSlider(C.Qt.Horizontal)
        self.slider.sliderMoved.connect(self.seek)
        playback_layout.addWidget(self.slider, 1)
        playback_layout.addWidget(button("Latest", "Return to latest records", lambda: self.seek(None)))
        layout.addWidget(playback_group)
        
        layout.addStretch()
        return tab

    def _populate_tasks(self):
        """Populate the task table from current projection."""
        if not self.p:
            self.task_table.setRowCount(0)
            return
        
        p = self.p
        v = p.v
        tasks = []
        
        for task_name in p.order:
            spec = p.spec[task_name]
            node = p.nodes.get(task_name, {})
            n = p.assignments.get(task_name, {})
            
            # Determine assigned worker
            assigned_worker = "—"
            for slot, assign in v.workers.items():
                if assign and assign[0] == task_name:
                    assigned_worker = {"asus": "ASUS", "i7": "Lenovo i7", "i9": "Lenovo i9", "gpu2": "Lenovo GPU 2"}.get(slot, slot)
                    break
            
            # Get timestamps
            start_time = stamp(node.get("start")) if "start" in node else "—"
            end_time = stamp(node.get("end")) if "end" in node else "—"
            
            # Validation result
            validation = "—"
            if node.get("status") == "accepted":
                validation = "PASS"
            elif node.get("status") == "failed":
                validation = "FAIL"
            elif node.get("status") == "validating":
                validation = "RUNNING"
            
            # Failure reason
            failure_reason = ""
            if node.get("status") == "failed":
                for attempt in p.checkpoint.get("attempts", []):
                    if attempt["task"] == task_name and attempt["status"] == "failed":
                        failure_reason = attempt.get("detail", "")[:100]
                        break
            
            tasks.append({
                "id": task_name,
                "title": spec.get("description", "").splitlines()[0] if spec.get("description") else "",
                "description": spec.get("description", ""),
                "worker": assigned_worker,
                "dependencies": ", ".join(spec.get("dependencies", [])) or "—",
                "category": spec.get("capability", "—"),
                "artifacts": ", ".join(spec.get("expected_files", [])) or "—",
                "state": node.get("status", "pending").upper(),
                "start": start_time,
                "end": end_time,
                "retries": str(node.get("attempt", 0) - 1) if node.get("attempt", 0) > 1 else "0",
                "validation": validation,
                "failure_reason": failure_reason,
            })
        
        # Apply filter
        self._filter_tasks()
        
        # Store full task data for detail view
        self._full_task_data = {t["id"]: t for t in tasks}

    def _filter_tasks(self):
        """Filter task table based on search text and show completed checkbox."""
        if not hasattr(self, '_full_task_data'):
            return
        
        filter_text = self.task_filter.text().lower()
        show_completed = self.task_show_all.isChecked()
        
        filtered_tasks = []
        for task in self._full_task_data.values():
            if filter_text and filter_text not in json.dumps(task).lower():
                continue
            if not show_completed and task["state"] in ("ACCEPTED", "FAILED", "CANCELLED"):
                continue
            filtered_tasks.append(task)
        
        self.task_table.setRowCount(len(filtered_tasks))
        for row, task in enumerate(filtered_tasks):
            for col, key in enumerate(["id", "title", "description", "worker", "dependencies", 
                                        "category", "artifacts", "state", "start", "end", 
                                        "retries", "validation"]):
                item = W.QTableWidgetItem(task[key])
                item.setToolTip(task[key])
                if key == "state":
                    color = {
                        "PENDING": "#919baa", "BLOCKED": "#79869a", "READY": "#65d6ef",
                        "QUEUED": "#cdabff", "ACTIVE": "#64aaff", "VALIDATING": "#f0ca6b",
                        "ACCEPTED": "#59dca5", "FAILED": "#ff8484", "RETRYING": "#ffa564",
                        "CANCELLED": "#ba97a7",
                    }.get(task["state"], "#919baa")
                    item.setForeground(G.QColor(color))
                self.task_table.setItem(row, col, item)
        
        self.task_table.resizeColumnsToContents()
        if self.task_table.columnCount() > 2:
            self.task_table.setColumnWidth(2, 250)  # Description column

    def _on_task_double_clicked(self, row: int, col: int):
        """Show task details on double-click."""
        task_id = self.task_table.item(row, 0).text()
        if task_id in self._full_task_data:
            task = self._full_task_data[task_id]
            detail = json.dumps(task, indent=2, ensure_ascii=False)
            if task["failure_reason"]:
                detail += f"\n\nFailure Reason: {task['failure_reason']}"
            self.task_detail.setPlainText(detail)

    def _export_tasks(self):
        """Export task table to CSV."""
        if not hasattr(self, '_full_task_data'):
            return
        path, _ = W.QFileDialog.getSaveFileName(self, "Export Tasks", "tasks.csv", "CSV Files (*.csv)")
        if not path:
            return
        import csv
        with open(path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["Task ID", "Title", "Description", "Assigned Worker", 
                            "Dependencies", "Category", "Expected Artifacts",
                            "State", "Start Time", "Completion Time", 
                            "Retry Count", "Validation Result", "Failure Reason"])
            for task in self._full_task_data.values():
                writer.writerow([task[k] for k in ["id", "title", "description", "worker", 
                                                   "dependencies", "category", "artifacts",
                                                   "state", "start", "end", "retries", 
                                                   "validation", "failure_reason"]])

    def _retry_failed(self):
        """Retry all failed tasks."""
        if not self.p:
            return
        # This would need backend support to re-queue failed tasks
        self.note("Retry failed: backend support needed")

    def _refresh_run(self):
        """Refresh the current run state."""
        if self.records:
            self.attach(self.records.folder)

    def _on_run_selected(self, index: int):
        """Handle run selection from dropdown."""
        # Would need to populate run selector with available runs
        pass

    def _run_action(self, mode: str):
        """Handle attach/replay/resume actions."""
        self.run_menu()  # Reuse existing menu logic

    def start(self):
        if "project" not in self.files or not ("brief" in self.files or "manifest" in self.files):
            self.note("Select a project directory and brief or manifest under Inputs")
            return
        self.launch(RUNS / ("desktop-" + uuid.uuid4().hex[:12]), self.files)

    def correct(self):
        parent = self.records.folder
        self.policy.setCurrentText(self.records.policy)
        target = parent / "gui-correction"
        if target.exists():
            self.note("Correction cycle already created")
            return
        self.launch(target, dict(project=parent, correction=parent))

    def launch(self, folder, files, resume=False):
        if self.busy():
            return
        try:
            if not resume:
                folder.mkdir(mode=0o700, parents=True, exist_ok=False)
            self.gate = folder / (".pause-" + uuid.uuid4().hex)
            args = [
                sys.executable,
                "-m",
                "control_center.workflow_job",
                "--folder",
                str(folder),
                "--policy",
                self.policy.currentText(),
                "--gate",
                str(self.gate),
            ]
            for k, path in files.items():
                args.extend(["--" + k, str(path)])
            if resume:
                args.append("--resume")
            with (folder / "workflow.log").open("ab") as log:
                self.child = subprocess.Popen(
                    args,
                    cwd=ROOT,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
            self.attach(folder)
            self.c.backend.adapter.scanned = 0
            self.controls()
        except OSError as exc:
            self.note(str(exc))

    def toggle_pause(self):
        if not self.busy():
            return
        marker = self.gate
        if marker.exists():
            marker.unlink()
        else:
            marker.touch()
        self.controls()

    def stop(self):
        if self.busy():
            self.child.terminate()
            self.note("V4 stopping · waiting for checkpoint")

    def attach(self, folder, replay=False):
        if not self.busy():
            self.child = None
        self.records = Records(folder, self.policy.currentText(), self.c.state.redactor)
        self.p = None
        self.selection = None
        self.last_render = None
        self.detail.clear()
        console = self.c.views["Workflow Console"]
        console.workflow_events = []
        console.invalidate()
        self.seek(1 if replay else None)
        self.playing = replay
        self.note(str(folder))

    def seek_phase(self, i):
        if self.p:
            indices = [n for n, num in self.p.phases if num == i]
            if indices:
                self.seek(indices[-1])

    def seek(self, n):
        self.cut = n
        self.playing = False
        self.next_read = 0

    def toggle_play(self):
        if not self.p:
            return
        if self.cut is None or self.cut >= self.p.length:
            self.cut = 1
        self.playing = not self.playing
        self.next_read = 0

    def select(self, name, slot):
        self.selection = (name or None, slot or None)
        self.next_read = 0
        self.last_render = None
        self.console()

    def console(self):
        if hasattr(self.c.manager, 'path'):
            self.c.manager.groups[0].select(2)

    def poll(self):
        self.controls()
        if not self.records or (not getattr(self,'presentation',self).isVisible() and self.selection is None and not self.busy()):
            return
        if self.future:
            if not self.future.done():
                return
            try:
                records, cut, selection, p, inspection = self.future.result()
                if records is self.records and cut == self.cut and selection == self.selection:
                    if self.last_render is not p:
                        self.p = p
                        self.render(p, inspection)
                        self.last_render = p
                    if self.playing:
                        self.cut = min(p.length, (self.cut or 0) + max(1, p.length // 160))
                        if cut == p.length:
                            self.playing = False
                            self.cut = None
            except Exception as exc:
                self.note("Read error · " + str(exc))
            self.future = None
        if time.monotonic() < self.next_read:
            return
        records, cut, selection = self.records, self.cut, self.selection
        active = self.busy()
        rendered = self.last_render

        def read():
            p = records.read(cut, live=cut is None)
            return (
                records,
                cut,
                selection,
                p,
                records.inspect(p, *selection, cut) if selection and rendered is not p else None,
            )

        self.future = self.c.backend.pool.submit(read)
        self.next_read = time.monotonic() + (0.2 if self.playing else 0.6 if active else 1.5)

    def refresh(self, snapshot):
        self.endpoints = snapshot["endpoints"]

    def render(self, p, inspection):
        v = p.v
        self.slider.setRange(1, max(1, p.length))
        self.slider.setValue(self.cut or p.length)
        self.play.setText("Ⅱ" if self.playing else "▶")
        mode = "Replay" if self.cut is not None else "Running" if self.busy() else "Attached"
        if self.child and self.child.poll() not in (None, 0):
            mode = f"Exit {self.child.returncode} · check workflow.log"
        self.note(
            f"{mode} · {self.records.folder.name} / {self.records.policy}"
            + (" · " + p.verdict if p.verdict else "")
        )
        for i, b in enumerate(self.phases, 1):
            status = v.phase.get(i, "pending")
            if i == 1 and 2 in v.phase and 1 not in v.phase:
                status = "supplied"
            if i == 1:
                b.setText("1 Plan · supplied" if status == "supplied" else "1 Plan")
            color = {
                "started": "#265996",
                "complete": "#21634f",
                "settled": "#21634f",
                "failed": "#803946",
                "blocked": "#694733",
                "paused": "#694733",
            }.get(status, "#29364a")
            b.setStyleSheet("background:" + color)
            b.setToolTip(PHASES[i - 1] + " · " + status)
        counts = Counter(n["status"] for n in p.nodes.values())
        active_workers = sum(1 for k in SLOTS if v.workers.get(k))
        way_text = f"{active_workers}-way" if active_workers > 1 else "1-way"
        self.stats.setText(
            f"{counts['accepted']}/{len(p.nodes)} accepted   ·   {counts['ready']} ready   ·   {way_text} requests {p.overlap:.2f}s   ·   native windows {p.native}"
        )
        # Populate tasks tab
        self._populate_tasks()
        for i, k in enumerate(SLOTS):
            assigned = v.workers.get(k)
            name = assigned[0] if assigned else p.last.get(k)
            n = p.assignments.get(k, {})
            model = n.get("model", "—").split("/")[-1]
            stage = (
                "idle" if v.slot_models[k] else "unavailable" if p.phase >= 3 else "awaiting preflight"
            )
            if name in v.validating:
                stage = "validating"
            elif assigned:
                stage = v.stage.get(k, "queued")
            if stage == "request active; backend stage N/A":
                stage = "request active"
            if assigned and v.engines.get(k, {}).get("native_state") == "loading":
                stage = "model loading"
            hw = v.hardware.get(k, {})
            rate = p.rates.get(k, hw.get("tok_s_now")) if assigned else None
            context = (
                v.engines.get(k, {}).get("context_tokens", hw.get("context_tokens")) if assigned else None
            )
            ep = self.endpoints.get(k, {})
            if (
                self.cut is None
                and not p.closed
                and assigned
                and ep.get("active")
                and ep.get("observed", 0) >= assigned[3]
                and time.time() - ep["observed"] < 5
            ):
                if rate is None:
                    rate = ep.get("rate")
                if context is None:
                    context = ep.get("context")
                if context is not None and ep.get("capacity"):
                    context = f"{context}/{ep['capacity']}"
            duration = n.get("end", p.now) - n["start"] if "start" in n else None
            start = stamp(n.get("start")) + (" · %.1fs" % duration if duration is not None else "")
            fields = [
                {"asus": "ASUS", "i7": "Lenovo i7", "i9": "Lenovo i9", "gpu2": "Lenovo GPU 2"}[k],
                model,
                (name or "—") + " · " + stage,
                start,
                ("%.1f t/s" % rate if rate is not None else "—")
                + " · "
                + str(context if context is not None else "—"),
                str(p.completed[k]) + " · " + p.validation.get(k, "—"),
                f"{p.failures[k]} · {p.retries[k]}",
                name if assigned and n["status"] == "queued" else str(hw.get("queued", "—")),
            ]
            for col, text in enumerate(fields):
                item = W.QTableWidgetItem(text)
                item.setToolTip(text)
                if not col:
                    item.setForeground(G.QColor(ACCENT))
                self.workers.setItem(i, col, item)
        for col in (0, 1, 3, 4, 5, 6, 7):
            self.workers.resizeColumnToContents(col)
        self.dag.graph(p, self.selection and self.selection[0])
        self.chart.timeline(p)
        if inspection:
            detail, events = inspection
            scroll = self.detail.verticalScrollBar().value()
            self.detail.setPlainText(json.dumps(detail, indent=2, ensure_ascii=False))
            self.detail.verticalScrollBar().setValue(scroll)
            console = self.c.views["Workflow Console"]
            if console.selector.findData("workflow") < 0:
                console.selector.addItem("Workflow selection", "workflow")
            console.workflow_events = events
            if self.last_render is None:
                console.selector.setCurrentIndex(console.selector.findData("workflow"))
            console.invalidate()
        elif p.verification:
            self.detail.setPlainText(json.dumps(self.c.state.redactor.clean(p.verification), indent=2))
        else:
            self.detail.setPlainText(p.overview)
