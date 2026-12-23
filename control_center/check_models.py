"""Sequential, bounded ASUS acceptance using the same operations as the widget."""
from .app import ROOT,DEFAULTS,EndpointRegistry,Backend,SharedState,Redactor
import json
registry=EndpointRegistry(ROOT)
state=SharedState(Redactor(e.credential for e in registry.endpoints.values()))
b=Backend(registry,state,DEFAULTS,ROOT)
report={}
try:
    for key in ('i7','i9','asus'):
        b.poll(key)
        ep=state.endpoints[key]
        report[key]={k:ep.get(k) for k in ('service','overlay','ssh_port','management','installed','connected')}
    for model in ('gpt-oss:20b','gemma4:12b','devstral-small-2:24b'):
        if b.request('asus','/api/ps')['models']: break
        b.operate('asus','load',model)
        loaded=b.request('asus','/api/ps')['models']
        row=report[model]=dict(resident=[m['name'] for m in loaded],capacity=[m.get('context_length') for m in loaded])
        if row['resident']==[model]:
            b.operate('asus','unload',model,True)
            row['released']=not b.request('asus','/api/ps')['models']
        print(model,row,flush=True)
finally:
    b.close()
    (ROOT/'control_center/validation/gui04-models.json').write_text(json.dumps(report,indent=2))
