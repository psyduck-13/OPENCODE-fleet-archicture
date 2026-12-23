import sys,time,tempfile,json
from PySide6 import QtWidgets as W,QtTest
from .app import Controller,DEFAULTS,ROOT,STYLE
app=W.QApplication([]);app.setStyleSheet(STYLE)
folder=tempfile.TemporaryDirectory()
c=Controller(app,DEFAULTS,folder.name,True)
b=c.backend
out=ROOT/'control_center/validation'
keys=sys.argv[2:] or ['i7','i9']
def wait(fs):
    while any(not f.done() for f in fs):
        app.processEvents(); time.sleep(.03)
    for f in fs:f.result()
def refresh():
    wait([b.pool.submit(b.poll,k) for k in keys])
    c.refresh()
refresh()
for action in sys.argv[1].split(','):
    for k in keys:
        e=c.state.endpoints[k]
        button=c.views['Status'].rows[k]['controls'].buttons[action]
        print(k,action,e['service'],e['active'],button.isEnabled(),flush=True)
        if button.isEnabled() and (action not in ('stop','restart') or e['active'] is False): button.click()
    wait(list(b.operations.values()))
    refresh()
    for k in keys:
        e=c.state.endpoints[k]
        print(k,e['service'],e.get('unit_state'),[(x['type'],x.get('error','')) for x in list(c.state.events[k])[-2:]],flush=True)
b.close()
