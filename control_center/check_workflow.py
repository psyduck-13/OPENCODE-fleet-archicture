"""Isolated Wayland acceptance of the dashboard's V4 controls and replay reader."""

import json
import sys
import tempfile
import time
from PySide6 import QtWidgets as W
from .app import Controller, DEFAULTS, STYLE, ROOT
from .core import WORKFLOW


out = ROOT / "control_center/validation/gui05"
folder = ROOT / "orchestrator-v4-runs/gui05-rgb"
app = W.QApplication([])
app.setStyleSheet(STYLE)
app.setQuitOnLastWindowClosed(False)
temp = tempfile.TemporaryDirectory()
c = Controller(app, DEFAULTS, temp.name, True)
m = c.manager
w = m.workflow()
w.window().resize(1070, 865)


def wait(test, seconds=10):
    end = time.monotonic() + seconds
    while not test():
        if time.monotonic() > end:
            raise TimeoutError(w.info.text())
        app.processEvents()
        time.sleep(0.03)
    app.processEvents()


def capture(name):
    app.processEvents()
    w.window().grab().save(str(out / (name + ".png")))


def seek(n):
    w.seek(n)
    old = w.p
    wait(lambda: w.p is not old and w.future is None or w.p is not old and w.slider.value() == n)


w.policy.setCurrentText("adaptive")
w.attach(ROOT / "orchestrator-v4-runs/dashboard-live-01")
wait(lambda: w.p is not None)
assert sum(w.p.completed.values()) == 11
assert abs(w.p.overlap - 38.281) < 0.002
w.select("count", "")
wait(lambda: "metric_count" in w.detail.toPlainText())
capture("replay")
print("Replayed", w.p.length, "events", w.p.native, "native windows", flush=True)
w.policy.setCurrentText("parallel")
if "--execute" in sys.argv:
    state = folder / "parallel/state.json"
    assert not json.loads(state.read_text())["attempts"]
    w.launch(folder, {"project": out}, resume=True)
    w.toggle_pause()
    wait(lambda: json.loads(state.read_text())["phase"] == "running" or not w.busy(), 30)
    assert w.busy() and not json.loads(state.read_text())["attempts"]
    w.stop()
    wait(lambda: not w.busy(), 30)
    assert json.loads(state.read_text())["phase"] == "paused"
    print("Cancelled at dispatch gate. Checkpoint paused.", flush=True)
    w.launch(folder, {"project": out}, resume=True)
    w.toggle_pause()
    wait(lambda: json.loads(state.read_text())["phase"] == "running" or not w.busy(), 30)
    assert w.busy()
    w.toggle_pause()
    wait(lambda: len(json.loads(state.read_text())["attempts"]) >= 3 or not w.busy(), 60)
    if w.busy():
        w.toggle_pause()
        m.transfer(WORKFLOW, m.owner("Work Pattern"))
        app.processEvents()
        m.detach(WORKFLOW)
        assert c.views[WORKFLOW] is w
        w.toggle_pause()
        print("Three dispatches, pause, merge and detach, resumed", flush=True)
    wait(lambda: not w.busy(), 700)
    print("Child exit", w.child.returncode, flush=True)
if "--recover" in sys.argv:
    w.launch(
        ROOT / "orchestrator-v4-runs/gui05-tools",
        dict(
            project=out,
            architecture=folder / "architecture.md",
            brief=out / "brief.md",
            manifest=out / "labels-tools.json",
            validator=out / "validator.py",
        ),
    )
    wait(lambda: not w.busy(), 730)
    print("Recovery exit", w.child.returncode, flush=True)
    sys.exit(w.child.returncode)
w.attach(folder)
wait(lambda: w.p is not None)
seek(
    next(
        j + 1
        for j, e in enumerate(w.records.events)
        if e.get("phase") == 1 and e.get("status") == "complete"
    )
)
assert not w.p.nodes and w.p.overview
capture("phase-1")
seek(next(j + 1 for j, e in enumerate(w.records.events) if e["type"] == "workflow_end"))
assert w.p.closed and "preflight" in w.p.overview
capture("offline")
w.attach(folder.parent / "gui05-tools")
wait(lambda: w.p is not None)
events = w.records.events
for i in range(2, 6):
    n = max(j + 1 for j, e in enumerate(events) if e.get("phase") == i and e["type"] == "phase")
    if i == 3:
        n = next(j for j, e in enumerate(events) if e["type"] == "request_end")
        w.selection = ("blue", None)
        w.last_render = None
    else:
        w.selection = None
    seek(n)
    if i == 3:
        assert len(w.p.v.requests) == 3
        assert any(e["type"] == "request_start" for e in c.views["Workflow Console"].workflow_events)
    capture("phase-" + str(i))
w.seek(None)
wait(lambda: w.p.closed)
assert w.p.verification["verdict"] == "accept" and sum(w.p.completed.values()) == 3
print(w.p.v.phase, w.p.verdict, w.p.overlap, w.p.native, flush=True)
capture("final")
w.tick.stop()
c.backend.close()
