"""Exercise existing ASUS model controls without a development workload."""
import json
from pathlib import Path
from .app import ROOT,DEFAULTS
from .registry import EndpointRegistry
from .core import SharedState,Redactor
from .backend import Backend

registry=EndpointRegistry(ROOT); state=SharedState(Redactor([e.credential for e in registry.endpoints.values()]))
backend=Backend(registry,state,DEFAULTS,ROOT/'.control-center-validation')
try:
    backend.poll('asus')
    before=backend.request('asus','/api/ps')['models']
    if before: raise SystemExit('Refusing control validation while existing models are resident')
    backend.operate('asus','load','gemma4:12b')
    loaded=backend.request('asus','/api/ps')['models']
    backend.operate('asus','unload','gemma4:12b',True)
    after=backend.request('asus','/api/ps')['models']
    report=dict(before=before,loaded=loaded,after=after,events=state.snapshot()['events'])
    (ROOT/'control_center/validation/model-controls.json').write_text(json.dumps(report,indent=2))
    assert loaded and not after
finally: backend.close()
