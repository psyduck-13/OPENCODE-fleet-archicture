"""Desktop screenshots from real archived records, without inference."""
import tempfile,time,json
from pathlib import Path
from PySide6 import QtWidgets as W
from .app import Controller,DEFAULTS,ROOT
app=W.QApplication([]);app.setQuitOnLastWindowClosed(False)
temp=tempfile.TemporaryDirectory();c=Controller(app,DEFAULTS,temp.name,True);window=c.manager.groups[0]
out=ROOT/'control_center/validation/gui05b'
def wait(seconds=1):
    end=time.monotonic()+seconds
    while time.monotonic()<end:app.processEvents();time.sleep(.02)
def capture(name):
    wait();window.grab().save(str(out/(name+'.png')))
window.resize(440,760)
from concurrent.futures import ThreadPoolExecutor
with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(c.backend.poll,c.registry.endpoints))
c.refresh();capture('status')
flow=c.views['Orchestration Workflow'];engine=flow.engine
window.select(1);engine.policy.setCurrentText('parallel');engine.attach(ROOT/'orchestrator-v4-runs/gui05-tools');wait(3)
assert engine.p and sum(engine.p.completed.values())==3
n=next(i for i,e in enumerate(engine.records.events) if e['type']=='request_end');engine.seek(n);wait(2);c.refresh()
for page,name in [(0,'workers'),(1,'tasks'),(2,'timeline'),(3,'controls')]:flow.select_page(page);capture(name)
engine.select('blue','');wait(2);c.refresh();assert c.views['Workflow Console'].workflow_events;capture('console')
window.select(3)
# Reuse captured historical sample values, without adding fabricated telemetry.
import sqlite3
with sqlite3.connect('file:'+str(ROOT/'.control-center/history.sqlite3')+'?mode=ro',uri=True) as db:
    end=db.execute("select max(ts) from records where kind='sample' and json_extract(data,'$.engagement')>0").fetchone()[0]
    samples=[json.loads(r[0]) for r in db.execute("select data from records where kind='sample' and ts between ? and ? order by ts",(end-55,end+5))]
with c.state.lock:
    c.state.samples.extend(samples);c.state.sample_revision+=1
graph=c.views['Work Pattern']
graph.window.setCurrentIndex(3)
c.backend.history_at=time.monotonic()
c.backend.session_history=samples
graph.started=end-55
c.refresh()
graph.manual=True
graph.plot.setXRange(end-55,end+5,padding=0)
graph.info.setText('Recorded session · '+time.strftime('%d %b %Y %H:%M',time.localtime(end)))
capture('activity')
window.toggle();capture('collapsed');window.toggle()
c.manager.save();print('size',window.width(),window.height(),'corner alpha',window.grab().toImage().pixelColor(0,0).alpha(),flush=True)
print('Management',{k:(v.get('management'),v.get('service'),v.get('api_auth')) for k,v in c.state.snapshot()['endpoints'].items()},flush=True)
engine.tick.stop();c.timer.stop();c.backend.close();c.tray.hide();window.hide()
