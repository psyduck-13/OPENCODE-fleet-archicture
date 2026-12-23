"""Bounded state, redaction, activity, history and crash-safe layout storage."""
from collections import defaultdict, deque
from pathlib import Path
import json
import math
import copy
import os
import re
import sqlite3
import threading
import time

WORKFLOW = 'Orchestration Workflow'
MODULES = ('Status', 'Service Control', 'Workflow Console', 'Work Pattern')
COLORS = dict(cloud='#A78BFA', i7='#3999EC', i9='#E8A23B', asus='#22B994')

class Redactor:
    def __init__(self, secrets=()):
        self.secrets = sorted((s for s in secrets if isinstance(s, str) and len(s)>3), key=len, reverse=True)
    def text(self, value):
        value = str(value)
        for secret in self.secrets:
            value = value.replace(secret, '[REDACTED]')
        value = re.sub(r'(?i)(bearer\s+)[^\s"\',}]+', r'\1[REDACTED]', value)
        value = re.sub(r'\b(?:sk-|sk_)[A-Za-z0-9_\-]{8,}', '[REDACTED]', value)
        value = re.sub(r'(?i)((?:api[_-]?key|password|access[_-]?token|refresh[_-]?token|authorization)["\s]*[:=]\s*["\']?)[^\s"\',}]+', r'\1[REDACTED]', value)
        return value
    def clean(self, value):
        if isinstance(value, dict):
            return {k: '[REDACTED]' if re.search(r'(?i)^(api.?key|password|authorization|access.?token|refresh.?token|secret|reasoning|reasoning_content|thinking)$', k) else self.clean(v) for k,v in value.items()}
        if isinstance(value, list): return [self.clean(x) for x in value]
        return self.text(value) if isinstance(value,str) else value


def clamp(value): return max(0., min(1., value))

def engagement(active_fraction, rate=None, baseline=None, context=None, capacity=None, weights=(.5,.3,.2)):
    if active_fraction is None: return None, 'unavailable: active duration'
    if active_fraction <= 0: return 0., 'idle'
    terms = [(weights[0], 1.)]
    missing = []
    if rate is not None and baseline and baseline > 0:
        terms.append((weights[1], clamp(rate/baseline)))
    else: missing.append('throughput baseline')
    if context is not None and capacity and capacity > 0:
        terms.append((weights[2], clamp(context/capacity)))
    else: missing.append('context')
    total = sum(w for w,_ in terms)
    result = 100 * clamp(active_fraction) * sum(w*v for w,v in terms) / total
    return result, 'reduced inputs: '+', '.join(missing) if missing else 'complete'

def active_fraction(intervals, start, end):
    if end <= start: return 0.
    clipped=sorted((max(a,start),min(b,end)) for a,b in intervals if b>start and a<end)
    total=0.; right=start
    for a,b in clipped:
        total+=max(0.,b-max(a,right)); right=max(right,b)
    return clamp(total/(end-start))

class SharedState:
    def __init__(self, redactor=None, max_events=2000, max_samples=7200):
        self.lock = threading.RLock()
        self.redactor = redactor or Redactor()
        self.endpoints = {}
        self.events = defaultdict(lambda: deque(maxlen=max_events))
        self.samples = deque(maxlen=max_samples)
        self.pending = deque(maxlen=20000)
        self.active = defaultdict(dict)
        self.intervals = defaultdict(lambda: deque(maxlen=2000))
        self.revision = 0
        self.sample_revision = 0
        self.event_revision = 0
        self.request_models = {}
        self.model_events = defaultdict(lambda: deque(maxlen=max_events))
    def update(self, key, **values):
        with self.lock:
            self.endpoints.setdefault(key, {}).update(self.redactor.clean(values))
            self.revision += 1
    def event(self, key, event, live=True):
        event = self.redactor.clean(dict(event))
        event.setdefault('ts', time.time())
        with self.lock:
            event['endpoint']=key
            request=event.get('request')
            if event.get('model') and request:
                self.request_models[request]=event['model']
                if len(self.request_models)>2000: self.request_models.pop(next(iter(self.request_models)))
            model=event.get('model') or self.request_models.get(request)
            if model: event['model']=model
            if key=='asus' and model: self.model_events[model].append(event)
            if event.get('type')=='request_end': self.request_models.pop(request,None)
            self.events[key].append(event)
            self.event_revision += 1
            self.pending.append(('event', key, event['ts'], event))
            if live:
                request = event.get('request')
                if request and event.get('type') == 'request_start': self.active[key][request] = event['ts']
                if request and event.get('type') == 'request_end':
                    start=self.active[key].pop(request, None)
                    if start is not None: self.intervals[key].append((start,event['ts']))
            self.revision += 1
    def snapshot(self, include_events=True, include_samples=True):
        # Events and samples are append-only records. Copy containers, not every
        # historical record on every GUI tick; endpoint dictionaries remain isolated.
        with self.lock:
            return dict(endpoints=copy.deepcopy(self.endpoints),
                        events=dict(self.events_to_lists()) if include_events else {},
                        model_events={k:list(v) for k,v in self.model_events.items()} if include_events else {},
                        samples=list(self.samples) if include_samples else [],
                        revision=self.revision, sample_revision=self.sample_revision,
                        event_revision=self.event_revision,
                        active={k:len(v) for k,v in self.active.items()})
    def events_to_lists(self): return ((k,list(v)) for k,v in self.events.items())

class History:
    def __init__(self, path):
        path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        os.chmod(path, 0o600)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS records (kind TEXT, endpoint TEXT, ts REAL, data TEXT)')
        self.db.execute('CREATE INDEX IF NOT EXISTS record_time ON records(ts)')
    def flush(self, state):
        with state.lock:
            items = list(state.pending); state.pending.clear()
        if items:
            with self.db: self.db.executemany('INSERT INTO records VALUES (?,?,?,?)', [(k,e,t,json.dumps(d)) for k,e,t,d in items])
    def close(self): self.db.close()

class LayoutStore:
    def __init__(self, path): self.path=Path(path)
    def load(self):
        try:
            data=json.loads(self.path.read_text())
            seen=[]
            for group in data['groups']:
                for name in group['modules']:
                    if name not in (*MODULES,WORKFLOW) or name in seen: raise ValueError('invalid module membership')
                    seen.append(name)
                if not group['modules']: raise ValueError('empty group')
                if len(group['geometry']) != 4 or not all(isinstance(x,int) for x in group['geometry']): raise ValueError('invalid geometry')
            if not set(MODULES)<=set(seen): raise ValueError('missing modules')
            return data
        except (OSError, ValueError, KeyError, TypeError): return None
    def save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp=self.path.with_suffix('.tmp')
        with temp.open('w') as stream:
            os.chmod(temp,0o600); json.dump(data,stream); stream.flush(); os.fsync(stream.fileno())
        temp.replace(self.path)
