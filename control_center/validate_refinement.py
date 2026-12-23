"""Wayland GUI-03 acceptance: geometry screenshots, actual idle sample, short ASUS probe."""
import os
os.environ['OPENBLAS_NUM_THREADS']='1'
os.environ['OMP_NUM_THREADS']='1'
import json
import time
from pathlib import Path
import psutil
from PySide6 import QtWidgets as W, QtCore as C
from .app import Controller,DEFAULTS,ROOT
from .gui import STYLE
from .core import MODULES

OUT=ROOT/'control_center/validation/gui-03'; OUT.mkdir(exist_ok=True)
app=W.QApplication([]); app.setStyleSheet(STYLE); app.setQuitOnLastWindowClosed(False)
controller=Controller(app,DEFAULTS,ROOT/'.control-center-gui03-validation')
manager=controller.manager; manager.restore_default()
process=psutil.Process(); started=time.monotonic(); stage=0; deadline=started+15; cpu_start=None; wall_start=None; rss=[]
report=dict(platform=app.platformName(),screens=[dict(name=s.name(),scale=s.devicePixelRatio(),width=s.availableGeometry().width(),height=s.availableGeometry().height()) for s in app.screens()],idle_samples=[],assertions={})
probe_start=0; captured=False

def capture(name):
    controller.refresh(); app.processEvents()
    files=[]
    for index,g in enumerate(manager.groups):
        path=OUT/(name+(f'-{index+1}' if len(manager.groups)>1 else '')+'.png'); g.grab().save(str(path)); files.append(path.name)
    report.setdefault('screenshots',{})[name]=files

def finish():
    timer.stop(); report['finished']=time.time()
    (OUT/'desktop-validation.json').write_text(json.dumps(controller.state.redactor.clean(report),indent=2)); controller.shutdown()

def tick():
    global stage,deadline,cpu_start,wall_start,probe_start,captured
    now=time.monotonic()
    console=controller.views['Workflow Console']
    if now-started>240: report['timeout']=True; finish(); return
    if stage==0 and now>=deadline:
        capture('default-expanded'); report['default_geometry']=[manager.groups[0].width(),manager.groups[0].height()]
        cpu_start=process.cpu_times(); wall_start=now; stage=1; deadline=now+15
    elif stage==1 and now>=deadline:
        cpu=process.cpu_times(); duration=now-wall_start; memory=process.memory_info().rss/1024**2
        report['idle_samples'].append(dict(duration_s=duration,cpu_percent=100*((cpu.user+cpu.system)-(cpu_start.user+cpu_start.system))/duration,rss_mib=memory))
        cpu_start=cpu; wall_start=now; deadline=now+15
        (OUT/'idle-progress.json').write_text(json.dumps(report,indent=2))
        if len(report['idle_samples'])==4:
            values=report['idle_samples']; report['idle_cpu_percent']=sum(v['cpu_percent']*v['duration_s'] for v in values)/sum(v['duration_s'] for v in values); report['idle_rss_mib']=sum(v['rss_mib'] for v in values)/4
            report['assertions']['idle_cpu_below_2']=report['idle_cpu_percent']<2; report['assertions']['idle_rss_below_200']=report['idle_rss_mib']<200
            for module in manager.modules.values(): module.toggle(); app.processEvents()
            stage=2; deadline=now+1
    elif stage==2 and now>=deadline:
        capture('fully-collapsed'); report['collapsed_heights']={n:m.height() for n,m in manager.modules.items()}; report['collapsed_group_height']=manager.groups[0].height()
        report['assertions']['module_height_32']=all(m.height()<=32 for m in manager.modules.values()); report['assertions']['collapsed_no_blank_space']=manager.groups[0].height()<200
        manager.restore_default()
        for name in MODULES: manager.detach(name)
        stage=3; deadline=now+1
    elif stage==3 and now>=deadline:
        capture('detached'); report['detached_geometry']=[dict(names=list(g.names),width=g.width(),height=g.height()) for g in manager.groups]
        report['assertions']['detached_landscape']=all(g.width()>g.height() for g in manager.groups)
        manager.merge(manager.owner('Service Control'),manager.owner('Status')); manager.merge(manager.owner('Work Pattern'),manager.owner('Workflow Console'))
        stage=4; deadline=now+1
    elif stage==4 and now>=deadline:
        capture('merged'); manager.restore_default()
        console=controller.views['Workflow Console']; console.selector.setCurrentIndex(console.selector.findData('gemma4:12b'))
        with controller.state.lock:
            loaded=controller.state.endpoints['asus'].get('loaded',[])
        if loaded:
            report['probe_skipped']='Existing model resident; refusing to displace another session'; finish(); return
        report['probe_started']=time.time(); controller.backend.submit('asus','probe','gemma4:12b'); probe_start=now; stage=5
    elif stage==5:
        with controller.state.lock: active=bool(controller.state.active['asus'])
        if active and not captured and now-probe_start>=1.5:
            capture('active-asus-inference'); report['active_capture_request_in_flight']=True; captured=True
            manager.detach('Workflow Console'); manager.detach('Work Pattern'); report['detached_during_request']=True
        if controller.backend.operations['asus'].done():
            snapshot=controller.state.snapshot(); report['probe_events']=[e for e in snapshot['events'].get('asus',[]) if e['ts']>=report['probe_started']]
            report['assertions']['real_output_received']=any(e.get('text')=='OK' for e in report['probe_events'])
            report['assertions']['positive_engagement']=any(s['endpoint']=='asus' and (s['engagement'] or 0)>0 for s in snapshot['samples'])
            manager.restore_default(); console.selector.setCurrentIndex(console.selector.findData('gemma4:12b')); capture('asus-output')
            controller.backend.submit('asus','unload','gemma4:12b',True); stage=6
    elif stage==6 and controller.backend.operations['asus'].done():
        report['after_unload']=controller.state.snapshot(False,False)['endpoints']['asus'].get('loaded'); report['assertions']['test_model_unloaded']=not report['after_unload']
        manager.save(); finish()

def guarded_tick():
    try: tick()
    except Exception as exc:
        report['harness_error']=type(exc).__name__+': '+str(exc); finish()

timer=C.QTimer(); timer.timeout.connect(guarded_tick); timer.start(200)
app.exec()
