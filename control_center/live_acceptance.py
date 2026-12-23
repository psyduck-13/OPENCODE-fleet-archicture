"""Isolated Wayland acceptance. Never changes the desktop's saved layout."""
import time,json,tempfile,threading
from concurrent.futures import ThreadPoolExecutor
from PySide6 import QtWidgets as W
from .app import Controller,ROOT,DEFAULTS,STYLE
from orchestrator_v4 import configured_worker,load
from engine_monitor import Engine,progress_window

def main():
    app=W.QApplication([]); app.setStyleSheet(STYLE)
    folder=tempfile.TemporaryDirectory()
    c=Controller(app,DEFAULTS,folder.name,True)
    b=c.backend
    out=ROOT/'control_center/validation'
    keys=('i7','i9','asus')
    cfg=load(ROOT/'opencode.json')
    engines={k:Engine(configured_worker(cfg,ROOT,n)) for k,n in zip(keys,('i7','i9','gpt-oss'))}
    g=c.manager.groups[0]
    def wait(fs):
        while any(not f.done() for f in fs):
            app.processEvents(); time.sleep(.025)
        return [f.result() for f in fs]
    def refresh():
        wait([b.pool.submit(b.poll,k) for k in keys])
        c.refresh()
    refresh()
    if c.state.endpoints['asus'].get('loaded')==[]:
        wait([b.pool.submit(b.operate,'asus','load','gpt-oss:20b')])
    wait([b.pool.submit(b.poll,'cloud')])
    refresh()
    for k in keys:
        e=c.state.endpoints[k]
        print(k,e.get('model'),e.get('service'),e.get('active'),e.get('capacity'),flush=True)
        if not e.get('inference_ready') or e.get('active') is not False or e['model']!=b.registry.endpoints[k].model:
            raise SystemExit('Readiness incomplete')
    c.views['Workflow Console'].clear_view()
    graph=c.views['Work Pattern']
    graph.mode.setCurrentText('concurrent')
    g.resize(560,1000)
    app.processEvents()
    g.grab().save(str(out/'allowance.png'))
    gate=threading.Barrier(3,timeout=5)
    def request(k):
        gate.wait()
        b.probe(k,limit=128,prompt='List the numbers from 1 to 100 in order, one number per line. Start immediately.')
    b.sample()
    fs=[b.pool.submit(request,k) for k in keys]
    previous=None
    report={'windows':[],'rates':{},'samples':0}
    captured=False
    while not all(f.done() for f in fs):
        samples=dict(zip(keys,wait([b.pool.submit(engines[k].sample) for k in keys])))
        window=progress_window(previous,samples)
        report['samples']+=1
        if window: report['windows'].append(dict(window,rates={k:window['advances'][k]/(samples[k]['end']-previous[k]['end']) for k in keys}))
        for k,x in samples.items():
            old=previous and previous[k]
            if old and 'count' in old and 'count' in x and old['instance']==x['instance'] and x['count']>old['count']:
                rate=(x['count']-old['count'])/(x['end']-old['end'])
                report['rates'][k]=rate
                c.state.update(k,active=True,rate=rate,generated=x['count'],observed=time.time())
            else: c.state.update(k,rate=None,active=None)
        previous=samples
        b.sample();c.refresh();app.processEvents()
        if all(c.state.active[k] for k in keys) and (not captured or window):
            g.grab().save(str(out/'fleet-active.png')); captured=True
            if window:
                graph.mode.setCurrentText('engagement');c.refresh();app.processEvents()
                g.grab().save(str(out/'fleet-engagement.png'))
                graph.mode.setCurrentText('concurrent')
        time.sleep(.13)
    report['errors']=[type(f.exception()).__name__ for f in fs if f.exception()]
    refresh(); b.sample();c.refresh()
    def stamp(k,t):return next(e['ts'] for e in c.state.events[k] if e['type']==t)
    report['overlap']=min(stamp(k,'request_end') for k in keys)-max(stamp(k,'request_start') for k in keys)
    for k in keys:
        report[k]=dict(active=c.state.endpoints[k]['active'],output_frames=sum(e['type']=='output_text' for e in c.state.events[k]),capacity=c.state.endpoints[k]['capacity'])
        v=c.views['Workflow Console'];v.selector.setCurrentIndex(v.selector.findData(k));v.refresh(c.state.snapshot());app.processEvents()
        v.grab().save(str(out/('console-'+k+'.png')))
    (out/'fleet-live.json').write_text(json.dumps(report,indent=2))
    print(len(report.pop('windows')),report,flush=True)
    b.close()
if __name__=='__main__':main()
