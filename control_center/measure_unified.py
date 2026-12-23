"""Measure a live test instance without altering production services."""
import tempfile,time,json,psutil
from pathlib import Path
from PySide6 import QtWidgets as W
from .app import Controller,DEFAULTS,ROOT
app=W.QApplication([]);app.setQuitOnLastWindowClosed(False);tmp=tempfile.TemporaryDirectory();c=Controller(app,DEFAULTS,tmp.name,False)
p=psutil.Process();start=time.monotonic();samples=[];last=start;p.cpu_percent()
while time.monotonic()-start<80:
 app.processEvents();time.sleep(.03)
 now=time.monotonic()
 if now-last>=13:
  cpu=p.cpu_percent();last=now
  if now-start>20:samples.append(dict(cpu=cpu,rss_mib=p.memory_info().rss/2**20))
assert len(samples)==5
data=dict(seconds=round(last-start-13,2),samples=samples,mean_cpu=sum(x['cpu'] for x in samples)/len(samples),peak_rss_mib=max(x['rss_mib'] for x in samples),mode='live Status, unified test instance')
(ROOT/'control_center/validation/gui05b/idle.json').write_text(json.dumps(data,indent=2));print(data,flush=True)
c.views['Orchestration Workflow'].engine.tick.stop();c.timer.stop();c.backend.close();c.tray.hide();c.manager.groups[0].hide()
