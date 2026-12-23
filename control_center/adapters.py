"""Incremental V4/OpenCode log readers with independent offsets and bounded reads."""
import json
import time
from pathlib import Path

class EventAdapter:
    def __init__(self, root, state):
        self.root=Path(root); self.state=state; self.offsets={}; self.paths=[]; self.scanned=0
        self.started=time.time(); self.fingerprints={}
    def scan(self):
        if time.monotonic()-self.scanned < 30: return
        self.scanned=time.monotonic()
        self.paths=list((self.root/'orchestrator-v4-runs').rglob('events.jsonl')) + list((self.root/'orchestrator-v4-runs').rglob('*.ndjson'))
    def poll(self):
        self.scan()
        for path in self.paths:
            try:
                stat=path.stat(); inode=stat.st_ino
                fingerprint=(inode,stat.st_size,stat.st_mtime_ns)
                if self.fingerprints.get(path)==fingerprint: continue
                old_inode, offset=self.offsets.get(path,(inode,max(0,stat.st_size-128000)))
                if inode!=old_inode or stat.st_size<offset: offset=0
                with path.open('rb') as stream:
                    stream.seek(offset)
                    if path not in self.offsets and offset: stream.readline()
                    for _ in range(150):
                        before=stream.tell(); line=stream.readline(1_000_001)
                        if not line: break
                        if not line.endswith(b'\n'):
                            stream.seek(before); break
                        try: self.consume(path,json.loads(line))
                        except (ValueError, TypeError, KeyError): pass
                    self.offsets[path]=(inode,stream.tell())
                    if stream.tell()>=stat.st_size: self.fingerprints[path]=fingerprint
            except OSError: continue
    def consume(self,path,event):
        if not isinstance(event,dict): return
        if path.name=='events.jsonl':
            key=event.get('slot','cloud')
            self.state.event(key,event,live=event.get('ts',0)>=self.started)
            return
        # OpenCode worker output is already exposed by the existing CLI.
        parts=path.parts
        key='cloud'
        for part in parts:
            if part.endswith('-i7'): key='i7'
            elif part.endswith('-i9'): key='i9'
            elif part.endswith('-gpu2'): key='gpu2'
            elif any(part.endswith('-'+m) for m in ('gpt-oss','gemma','devstral')): key='asus'
        model=None
        for segment in parts:
            for alias,name in [('gpt-oss','gpt-oss:20b'),('gemma','gemma4:12b'),('devstral','devstral-small-2:24b')]:
                if segment.endswith('-'+alias): model=name
        kind=event.get('type','event'); part=event.get('part') or {}
        if kind in ('reasoning','reasoning_content','thinking') or (isinstance(part,dict) and part.get('type') in ('reasoning','reasoning_content','thinking')):return
        ts=event.get('timestamp',time.time()*1000)
        if not isinstance(ts,(int,float)): ts=time.time()*1000
        if ts>1e11: ts/=1000
        self.state.event(key,dict(ts=ts,type='opencode.'+kind,part=part,model=model,source=str(path.relative_to(self.root))),live=False)
