"""One concurrent probe per host. Requires an idle, provisioned fleet."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from .app import ROOT,DEFAULTS,EndpointRegistry,SharedState,Backend,Redactor
from engine_monitor import Engine,progress_window
from orchestrator_v4 import configured_worker,load

def main():
    registry=EndpointRegistry(ROOT)
    state=SharedState(Redactor(e.credential for e in registry.endpoints.values()))
    backend=Backend(registry,state,DEFAULTS,ROOT)
    keys=('i7','i9','asus')
    cfg=load(ROOT/'opencode.json')
    engines={k:Engine(configured_worker(cfg,ROOT,n)) for k,n in zip(keys,('i7','i9','gpt-oss'))}
    try:
        for k in keys:
            backend.poll(k)
            ep=state.endpoints[k]
            if not ep.get('inference_ready') or ep.get('active') is not False or (k=='asus' and ep['model']!='gpt-oss:20b'):
                raise SystemExit(k+' requires idle model readiness')
        # Write a dedicated V4-compatible event stream for the desktop adapter.
        directory=ROOT/'orchestrator-v4-runs'/'control-center-probes'
        directory.mkdir(exist_ok=True)
        path=directory/'events.jsonl'
        previous=None
        progress=None
        with path.open('a',buffering=1) as stream, ThreadPoolExecutor(3) as pool:
            def flush():
                with state.lock:
                    while state.pending:
                        kind,k,ts,event=state.pending.popleft()
                        if kind=='event': stream.write(json.dumps(dict(event,slot=k))+'\n')
            for k in keys: backend.submit(k,'probe',registry.endpoints[k].model)
            while any(not f.done() for f in backend.operations.values()):
                flush()
                samples=dict(zip(keys,pool.map(lambda k:engines[k].sample(),keys)))
                progress=progress or progress_window(previous,samples)
                previous=samples
                time.sleep(.25)
            flush()
        def stamp(k,kind):
            return next(e['ts'] for e in state.events[k] if e['type']==kind)
        overlap=min(stamp(k,'request_end') for k in keys)-max(stamp(k,'request_start') for k in keys)
        print(json.dumps(dict(overlap_seconds=max(0,overlap),native_progress=progress,
            failures=[k for k in keys if any(e['type']=='operation_error' for e in state.events[k])])))
    finally: backend.close()

if __name__=='__main__': main()
