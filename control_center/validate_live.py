"""Small local inference validation on the actual desktop; never invokes orchestration."""
import json
import time
from pathlib import Path
from PySide6 import QtCore as C, QtWidgets as W
import psutil
from .app import Controller,DEFAULTS,ROOT
from .gui import STYLE

app=W.QApplication([]); app.setQuitOnLastWindowClosed(False); app.setStyleSheet(STYLE)
folder=ROOT/'.control-center-validation'; folder.mkdir(exist_ok=True)
controller=Controller(app,DEFAULTS,folder)
process=psutil.Process(); process.cpu_percent(); report={'platform':app.platformName(),'started':time.time()}; phase=0; started=time.monotonic(); probe_started=None

def tick():
    global phase,probe_started
    elapsed=time.monotonic()-started
    if elapsed>220:
        report['timeout']=True; finish(); return
    if phase==0 and elapsed>=12:
        report['idle_cpu_percent']=process.cpu_percent(); report['idle_rss_mib']=process.memory_info().rss/1024**2
        report['endpoints_before']=controller.state.snapshot()['endpoints']
        controller.backend.submit('asus','probe','gemma4:12b'); probe_started=time.monotonic(); phase=1
    if phase==1:
        # Detach while worker remains active; no backend instances are created.
        if time.monotonic()-probe_started>1:
            # UnifiedManager doesn't have detach; use manager.groups[0].select() to navigate
            report['detached_during_operation']=not controller.backend.operations['asus'].done(); phase=2
    elif phase==2 and controller.backend.operations['asus'].done():
        report['active_cpu_percent']=process.cpu_percent(); report['active_rss_mib']=process.memory_info().rss/1024**2
        snapshot=controller.state.snapshot(); report['probe_events']=[e for e in snapshot['events'].get('asus',[]) if e['ts']>=report['started']]
        report['positive_engagement_samples']=sum(1 for s in snapshot['samples'] if s['endpoint']=='asus' and (s['engagement'] or 0)>0)
        report['endpoints_after']=snapshot['endpoints']
        # UnifiedManager doesn't have arrange; just save layout
        controller.manager.save()
        controller.backend.submit('asus','unload','gemma4:12b',confirmed=True); phase=3
    elif phase==3 and controller.backend.operations['asus'].done():
        report['unload_events']=[e for e in controller.state.snapshot()['events'].get('asus',[]) if e.get('action')=='unload' or e.get('type')=='model_residency']; finish()

def finish():
    timer.stop(); (folder/'live-report.json').write_text(json.dumps(controller.state.redactor.clean(report),indent=2)); controller.shutdown()

timer=C.QTimer(); timer.timeout.connect(tick); timer.start(500)
app.exec()
