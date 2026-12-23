"""One shared worker scheduler; all I/O occurs outside Qt's presentation thread."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
import json
import os
import queue
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import psutil
from backend_telemetry import NoRedirect
from engine_monitor import ollama_runner
from .fleet import codex_usage, find_opencode_binary, opencode_active_accounts, opencode_live_usage
from .core import History, engagement, active_fraction
from .adapters import EventAdapter
from .cloud_supervisor import CloudSupervisorRouter, SupervisorMode, ProviderState


def command(args, timeout=8):
    result=subprocess.run(args,stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=timeout)
    if result.returncode: raise RuntimeError((result.stderr or result.stdout or 'command failed')[:600])
    return result.stdout.strip()

class ServiceManager:
    def __init__(self, registry, config): self.registry=registry; self.config=config
    def ssh(self,key):
        spec=self.config.get('management',{}).get(key,{})
        host=spec.get('ssh_alias','')
        if not host or host.startswith('-') or any(c.isspace() for c in host): raise RuntimeError('No verified SSH management alias configured')
        return ['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=3',host]
    def unit(self,key):
        import re
        unit=self.config.get('management',{}).get(key,{}).get('unit','')
        if not re.fullmatch(r'[A-Za-z0-9_.@-]+\.service',unit): raise RuntimeError('No verified service unit configured')
        return unit
    def capability(self,key):
        if key=='asus':
            # Noninteractive authorization only; no password requests in background.
            try:
                command(['sudo','-n','-l','/usr/bin/systemctl','stop','ollama.service'])
                command(['sudo','-n','-l','/usr/bin/systemctl','start','ollama.service'])
                return True,'Scoped local management available'
            except Exception: return False,'Local service control requires scoped systemctl permission'
        try:
            ssh=self.ssh(key); unit=self.unit(key)
            command(ssh+['true'])
            output=command(ssh+['systemctl','--user','show',unit,'-p','LoadState','-p','CanStart','-p','CanStop'])
            if 'LoadState=loaded' not in output: raise RuntimeError('SSH authenticated; designated user service is not installed')
            if not {'CanStart=yes','CanStop=yes'} <= set(output.splitlines()): raise RuntimeError('User service start/stop permissions unavailable')
            return True,'Verified host key, authenticated SSH and designated user service'
        except Exception as exc: return False,str(exc)
    def action(self,key,action):
        if action not in ('start','stop'): raise ValueError('unsupported service action')
        if key=='asus': args=['sudo','-n','/usr/bin/systemctl',action,'ollama.service']
        else: args=self.ssh(key)+['systemctl','--user',action,self.unit(key)]
        command(args,90)
    def stopped(self,key):
        args=['systemctl','show','ollama.service','-p','MainPID','-p','ActiveState'] if key=='asus' else self.ssh(key)+['systemctl','--user','show',self.unit(key),'-p','MainPID','-p','ActiveState']
        output=command(args)
        return 'MainPID=0' in output and 'ActiveState=inactive' in output

class Backend:
    def __init__(self, registry, state, config, data_dir):
        self.registry=registry; self.state=state; self.config=config; self.data_dir=Path(data_dir)
        self.services=ServiceManager(registry,config)
        self.stop_event=threading.Event(); self.thread=None
        self.pool=ThreadPoolExecutor(max_workers=8,thread_name_prefix='control-center')
        self.pending={}; self.operations={}; self.op_lock=threading.Lock(); self.last={}
        self.session_history=[]; self.history_future=None; self.history_at=0
        self.baselines={}; self.active_seconds={}; self.previous_activity={}
        self.started=time.time(); self.last_sample=self.started; self.cpu_previous=None
        self.adapter=EventAdapter(registry.root,state)
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
        
        # Initialize cloud supervisor router
        mode_str = config.get('supervisor_mode', 'auto')
        try:
            mode = SupervisorMode(mode_str)
        except ValueError:
            mode = SupervisorMode.AUTO
        self.cloud_supervisor = CloudSupervisorRouter(self, state, config, data_dir, mode)
        self.cloud_supervisor.on_state_change = self._on_cloud_state_change
        self.cloud_supervisor.on_failover = self._on_cloud_failover
        self.cloud_supervisor.on_recovery = self._on_cloud_recovery
        
        for key,e in registry.endpoints.items():
            state.update(key,name=e.name,model=e.model,backend=e.backend,url=e.url,service='checking',active=None,management=False,management_detail='Not verified',rate=None,context=None,capacity=None)
    def request(self,key,path,data=None,timeout=3):
        ep=self.registry.endpoints[key]
        request=urllib.request.Request(ep.url+path,data=json.dumps(data).encode() if data is not None else None,headers={'Authorization':'Bearer '+ep.credential,'Content-Type':'application/json'})
        with self.opener.open(request,timeout=timeout) as response: return json.load(response)
    def start(self):
        self.thread=threading.Thread(target=self.run,name='control-center-monitor',daemon=True); self.thread.start()
    def run(self):
        history=History(self.data_dir/'history.sqlite3'); next_sample=0; next_flush=0
        try:
            while not self.stop_event.wait(.5):
                now=time.monotonic()
                for key in self.registry.endpoints:
                    if key not in self.pending and now-self.last.get(key,-100)>=self.health_interval(key):
                        self.pending[key]=self.pool.submit(self.poll,key); self.last[key]=now
                for key,future in list(self.pending.items()):
                    if future.done():
                        try: future.result()
                        except Exception as exc: self.state.event(key,dict(type='monitor_error',error=str(exc)))
                        del self.pending[key]
                self.adapter.poll()
                # Cloud supervisor periodic tick
                self.cloud_supervisor.tick()
                if now>=next_sample or (self.is_active() and time.time()-self.last_sample>=self.config.get('graph_interval',1)):
                    self.sample(); next_sample=now+(self.config.get('graph_interval',1) if self.is_active() else self.config.get('idle_graph_interval',5))
                if now>=next_flush:
                    history.flush(self.state); next_flush=now+5
        finally:
            history.flush(self.state); history.close()
    def is_active(self,key=None):
        with self.state.lock:
            keys=[key] if key else list(self.state.endpoints)
            return any(self.state.active[k] or self.state.endpoints[k].get('active') is True for k in keys)
    def health_interval(self,key):
        if key in ('cloud', 'nvidia', 'openai'): return 3
        return self.config.get('active_health_interval',2) if self.is_active(key) else self.config.get('idle_health_interval',15)

    def refresh(self, key):
        """Refresh a specific endpoint - can be called from GUI refresh button."""
        # This triggers an immediate poll for the given endpoint
        if key in self.registry.endpoints:
            self.poll(key)
            # Update last refresh timestamp
            self.state.update(key, last_refresh=time.time())
            # Trigger a state update to notify GUI
            self.state.event('refresh', dict(key=key, timestamp=time.time()))
        return True

    def _probe_cloud_connectivity(self, url, api_key=None, timeout=4):
        """Perform a lightweight real HTTP connectivity + latency probe (never simulated)."""
        if not url:
            return False, 'no URL configured', None, None
        probe_url = url.rstrip('/') + '/models'
        headers = {'Accept': 'application/json'}
        if api_key:
            headers['Authorization'] = 'Bearer ' + api_key
        req = urllib.request.Request(probe_url, headers=headers, method='GET')
        started = time.monotonic()
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                latency_ms = round((time.monotonic() - started) * 1000, 1)
                return True, f'connected (HTTP {resp.status})', latency_ms, resp.status
        except urllib.error.HTTPError as exc:
            latency_ms = round((time.monotonic() - started) * 1000, 1)
            if exc.code in (401, 403):
                if api_key:
                    return False, f'auth rejected (HTTP {exc.code})', latency_ms, exc.code
                return True, f'reachable (OpenCode auth · HTTP {exc.code})', latency_ms, exc.code
            if exc.code == 429:
                return True, 'rate limited (HTTP 429)', latency_ms, exc.code
            return False, f'HTTP {exc.code}', latency_ms, exc.code
        except Exception as exc:
            return False, f'unreachable ({type(exc).__name__})', None, None

    def poll(self,key):
        ep=self.registry.endpoints[key]
        if key in ('cloud', 'nvidia', 'openai'):
            # Poll NVIDIA and OpenAI cloud endpoints independently
            is_nvidia = key in ('nvidia', 'cloud')
            provider_key = 'nvidia' if is_nvidia else 'openai'
            throttle_key = f'{provider_key}_auth'

            # Always refresh fast local OpenCode DB usage (live tok/s, requests, tokens, active state)
            live_oc = opencode_live_usage(provider_key)
            p = self.cloud_supervisor.providers.get(provider_key)
            with self.state.lock:
                tracked_active = bool(self.state.active.get(key)) or (is_nvidia and bool(self.state.active.get('cloud')))
            is_active_now = tracked_active or bool(live_oc.get('active'))
            merged_requests = max(p.total_requests if p else 0, live_oc.get('total_requests', 0))
            merged_tokens = max(p.total_tokens if p else 0, live_oc.get('total_tokens', 0))

            if time.monotonic()-self.last.get(throttle_key,-1000)<=60:
                self.state.update(
                    key,
                    active=is_active_now,
                    active_count=max(len(self.state.active.get(key, {})), live_oc.get('active_count', 0)),
                    rate=live_oc.get('rate'),
                    context=live_oc.get('context'),
                    total_requests=merged_requests,
                    total_tokens=merged_tokens,
                    observed=time.time(),
                )
                return

            if True:
                self.last[throttle_key]=time.monotonic()
                accounts_map = {}
                try:
                    accounts_map = opencode_active_accounts()
                except Exception:
                    accounts_map = {}

                acct_bucket = accounts_map.get(provider_key) or {}
                active_acct = acct_bucket.get('active')
                all_accts = [a.get('label', '') for a in acct_bucket.get('accounts', []) if a.get('label')]
                active_account_label = active_acct.get('label') if active_acct else None
                active_account_email = active_acct.get('email') if active_acct else None
                active_account_method = active_acct.get('method') if active_acct else None

                if active_acct:
                    has_cred = True
                    if is_nvidia:
                        auth = f"{active_account_label} ({'API key' if active_account_method == 'key' else active_account_method} stored)"
                    else:
                        auth = f"{active_account_label} ({active_account_email})" if active_account_email else f"{active_account_label} ({active_account_method} stored)"
                else:
                    try:
                        output=command([find_opencode_binary(),'auth','list'],15)
                        if is_nvidia:
                            has_cred = 'nvidia' in output.lower() or bool(os.environ.get('NVIDIA_API_KEY'))
                            auth='NVIDIA credential registered' if has_cred else 'No NVIDIA credential reported'
                        else:
                            has_cred = 'openai' in output.lower() or bool(os.environ.get('OPENAI_API_KEY'))
                            auth='OpenAI credential registered' if has_cred else 'No OpenAI credential reported'
                    except Exception:
                        has_cred = bool(os.environ.get('NVIDIA_API_KEY' if is_nvidia else 'OPENAI_API_KEY'))
                        auth='env key present' if has_cred else 'unavailable'

                usage = {}
                usage_account_mismatch = False
                usage_account_email = None
                if not is_nvidia:
                    try: usage=codex_usage()
                    except Exception: usage={}
                    if usage:
                        self.state.update(key,usage_success=usage['updated'])
                        usage_account_email = usage.get('account_email')
                        if active_account_email and usage_account_email and active_account_email.lower() != usage_account_email.lower():
                            usage_account_mismatch = True

                env_key = os.environ.get('NVIDIA_API_KEY' if is_nvidia else 'OPENAI_API_KEY')
                connected, connectivity, latency_ms, http_status = self._probe_cloud_connectivity(ep.url, env_key)

                # Get provider state from cloud supervisor
                provider_state = self.cloud_supervisor.get_provider_state(provider_key)
                p = self.cloud_supervisor.providers.get(provider_key)
                designation = 'Active Supervisor' if self.cloud_supervisor.active_provider == provider_key else 'Standby'
                with self.state.lock:
                    tracked_active = bool(self.state.active.get(key)) or (is_nvidia and bool(self.state.active.get('cloud')))
                    prev_ep = dict(self.state.endpoints.get(key, {}))

                is_available = connected and has_cred and (provider_state not in (ProviderState.AUTH_FAILED, ProviderState.UNAVAILABLE, ProviderState.COOLDOWN) if provider_state else True)
                service_label = 'available' if is_available else ('cooldown' if provider_state == ProviderState.COOLDOWN else 'rate limited' if provider_state == ProviderState.RATE_LIMITED else 'auth required' if not has_cred else 'unreachable' if not connected else 'standby')

                self.state.update(key,
                    auth=auth,
                    active_account=active_account_label,
                    active_account_email=active_account_email,
                    registered_accounts=all_accts,
                    usage=usage if not is_nvidia else {},
                    usage_account_mismatch=usage_account_mismatch,
                    usage_account_email=usage_account_email,
                    allowance='Codex subscription' if (usage and not is_nvidia) else ('NVIDIA NIM API' if is_nvidia else 'unavailable'),
                    service=service_label,
                    connected=connected,
                    available=is_available,
                    connectivity=connectivity,
                    latency_ms=latency_ms,
                    http_status=http_status,
                    designation=designation,
                    observed=time.time(),
                    last_success=time.time() if connected else prev_ep.get('last_success'),
                    active=is_active_now,
                    active_count=max(len(self.state.active.get(key, {})), live_oc.get('active_count', 0)),
                    rate=live_oc.get('rate'),
                    context=live_oc.get('context'),
                    provider_state=provider_state.value if provider_state else 'unknown',
                    consecutive_failures=p.consecutive_failures if p else 0,
                    cooldown_remaining=max(0, p.cooldown_until - time.time()) if p else 0,
                    recovery_probes_passed=p.recovery_probes_passed if p else 0,
                    tasks_completed_fallback=p.tasks_completed_during_fallback if p else 0,
                    total_requests=merged_requests,
                    total_tokens=merged_tokens,
                    rate_limit_events=p.rate_limit_events if p else 0,
                    failover_events=p.failover_events if p else 0,
                    last_failure_reason=(p.last_failure_reason if p and p.last_failure_reason else '—'),
                )
            return
        values=dict(generated=None,stale=False,error=None,observed=time.time(),active_count=None,rate=None,context=None,capacity=None,active=None,cpu=None,gpu=None,allocation=None,host_port=urlsplit(ep.url).netloc if ep.url else '')
        if key!='asus':
            host=urlsplit(ep.url).hostname
            try:
                command(['ping','-n','-c','1','-W','1',host],2); values['overlay']='ZeroTier-address ICMP reachable'
            except Exception: values['overlay']='ZeroTier-address ICMP unavailable (offline or filtered)'
            try:
                with socket.create_connection((host,22),timeout=2): values['ssh_port']='reachable'
            except OSError: values['ssh_port']='unreachable'
        if time.monotonic()-self.last.get(key+'_management',-1000)>60 or (key!='asus' and values.get('ssh_port')=='reachable' and self.state.endpoints[key].get('ssh_port')=='unreachable'):
            ok,reason=self.services.capability(key)
            values.update(management=ok,management_detail=reason,ssh_auth='authenticated' if ok else reason,managed_service=False)
            if key!='asus':
                try:
                    output=command(self.services.ssh(key)+['systemctl','--user','show',self.services.unit(key),'-p','LoadState','-p','ActiveState','-p','MainPID'])
                    values.update(managed_service='LoadState=loaded' in output,service_unit_state=output.replace('\n','; '))
                except Exception: values['service_unit_state']='unavailable'
            else: values['managed_service']=ok
            self.last[key+'_management']=time.monotonic()
        if key=='asus' or values.get('management',self.state.endpoints[key].get('management')):
            try:
                prefix=[] if key=='asus' else self.services.ssh(key)
                unit='ollama.service' if key=='asus' else self.services.unit(key)
                show=['systemctl']+(['--user'] if prefix else [])+['show',unit,'-p','ActiveState','-p','ActiveEnterTimestamp']
                props=dict(line.split('=',1) for line in command(prefix+show).splitlines())
                values.update(unit_state=props['ActiveState'],running_since=props.get('ActiveEnterTimestamp') if props['ActiveState']=='active' else None)
            except Exception:
                values.update(unit_state=None,running_since=None,management=False)
        try:
            if ep.error: raise RuntimeError(ep.error)
            if key=='asus':
                loaded=self.request(key,'/api/ps')['models']; installed=self.request(key,'/api/tags')['models']
                values.update(service='ready',api_auth='local API reachable',model_state='loaded' if loaded else 'none loaded',inference_ready=bool(loaded),connected=True,loaded=loaded,installed=[m['name'] for m in installed],model=', '.join(m['name'] for m in loaded) or 'none loaded',cpu=psutil.cpu_percent(),ram_used=psutil.virtual_memory().used,ram_total=psutil.virtual_memory().total)
                from backend_telemetry import cpu_ticks
                ticks=cpu_ticks()
                if self.cpu_previous and ticks[0]>self.cpu_previous[0]: values['cpu']=100*(1-(ticks[1]-self.cpu_previous[1])/(ticks[0]-self.cpu_previous[0]))
                else: values['cpu']=None
                self.cpu_previous=ticks
                try:
                    gpu=command(['nvidia-smi','--query-gpu=utilization.gpu,memory.used,memory.total','--format=csv,noheader,nounits'],2).splitlines()[0].split(',')
                    values.update(gpu=float(gpu[0]),vram_used_mib=float(gpu[1]),vram_total_mib=float(gpu[2]))
                except Exception: pass
                if len(loaded)==1: values.update(capacity=loaded[0].get('context_length'),allocation=loaded[0].get('size_vram'))
                # A native runner exposes actual activity; residency alone never implies activity.
                if not loaded: values['active']=False
                else:
                    try:
                        _,url=ollama_runner()
                        with self.opener.open(url,timeout=1) as res: slots=json.load(res)
                        active=[s for s in slots if s.get('is_processing')]
                        values['active']=bool(active); values['active_count']=len(active)
                        if len(active)==1:
                            s=active[0]; values['context']=s.get('n_past')
                            count=s.get('next_token',[{}])[0].get('n_decoded')
                            values['generated']=count
                            self.rate(key,(s.get('id'),s.get('id_task')),count,values)
                    except Exception: pass
            else:
                h=self.request(key,'/health'); models=self.request(key,'/v1/models').get('data',[])
                ready=any(m.get('id')==ep.model for m in models) and h.get('status') in ('ok','ready','healthy')
                scheduler=h.get('scheduler',{}); active=scheduler.get('active')
                values.update(service='ready' if ready else 'loading / readiness unverified',api_auth='authenticated',model_state='ready' if ready else 'loading / unverified',inference_ready=ready,connected=True,active=bool(active) if isinstance(active,(int,float)) else None,active_count=active if isinstance(active,(int,float)) else None,health=h)
                live=h.get('live') or []
                if len(live)==1:
                    values['generated']=live[0].get('tokens'); values['rate']=live[0].get('tok_s_now'); values['context']=live[0].get('context_tokens')
                values['capacity']=h.get('context_length') or h.get('context_tokens')
                system=h.get('system',{}); gpu=next(iter(system.get('gpus') or []),{})
                values.update(cpu=system.get('engine_cpu_pct'),gpu=gpu.get('util'),vram_used_gb=gpu.get('mem_used_gb'),vram_total_gb=gpu.get('mem_total_gb'))
                if all(isinstance(system.get(k),(float,int)) for k in ('ram_total_gb','ram_avail_gb')):
                    values.update(ram_total=system['ram_total_gb']*1024**3,ram_used=(system['ram_total_gb']-system['ram_avail_gb'])*1024**3)
        except urllib.error.HTTPError as exc:
            values.update(connected=False,api_auth='rejected' if exc.code in (401,403) else 'unavailable',inference_ready=False,service='authentication failed' if exc.code in (401,403) else 'HTTP '+str(exc.code))
        except Exception as exc: values.update(connected=False,api_auth='unavailable',inference_ready=False,model_state='unavailable',service='offline',error=type(exc).__name__)
        if not values.get('connected') and key!='asus' and values.get('ssh_port')=='unreachable':
            values.update(unit_state=None,running_since=None,ssh_auth='unavailable',managed_service=False)
        if values.get('connected'):
            values['last_success']=time.time()
        else:
            values.update(model_state='unavailable',management=False if key!='asus' and values.get('ssh_port')!='reachable' else values.get('management',self.state.endpoints[key].get('management')))
        self.state.update(key,**values)
    def rate(self,key,instance,count,values):
        now=time.monotonic(); previous=self.previous_activity.get(key)
        if isinstance(count,(int,float)):
            if previous and previous[0]==instance and count>=previous[1] and now>previous[2]: values['rate']=(count-previous[1])/(now-previous[2])
            self.previous_activity[key]=(instance,count,now)
    def sample(self):
        now=time.time()
        with self.state.lock:
            for key,ep in self.state.endpoints.items():
                active=ep.get('active'); age=now-ep.get('observed',0)
                tracked=bool(self.state.active[key])
                if tracked: active=True
                elif age>self.health_interval(key)*2: active=None
                intervals=list(self.state.intervals[key])+[(start,now) for start in self.state.active[key].values()]
                measured=active_fraction(intervals,self.last_sample,now)
                fraction=measured if measured>0 else (None if active is None else float(active))
                fresh=age<=self.health_interval(key)*2
                rate=ep.get('rate') if fresh else None
                if not fresh and ep.get('observed') and not ep.get('stale'):
                    self.state.update(key,stale=True,active=None,management=False,context=None,rate=None,cpu=None,gpu=None)
                if rate and rate>0: self.baselines[key]=max(rate,self.baselines.get(key,0))
                value,quality=engagement(fraction,rate,self.baselines.get(key),ep.get('context'),ep.get('capacity'),self.config.get('engagement_weights',(.5,.3,.2)))
                seconds=now-self.last_sample
                if fraction is not None: self.active_seconds[key]=self.active_seconds.get(key,0)+seconds*fraction
                capacity=ep.get('capacity'); context=ep.get('context')
                row=dict(ts=now,endpoint=key,concurrent=max(len(self.state.active[key]),ep.get('active_count') or int(active is True)) if active is not None else None,engagement=value,quality=quality+('; request-timed activity' if measured>0 else '; sampled activity'),rate=rate,context=100*context/capacity if context is not None and capacity and fresh else None,cpu=ep.get('cpu'),gpu=ep.get('gpu'),duration=self.active_seconds.get(key,0) if fraction is not None else None)
                self.state.samples.append(row); self.state.pending.append(('sample',key,now,row))
            self.last_sample=now
            self.state.sample_revision += 1
    def submit(self,key,action,model=None,confirmed=False,on_done=None,force=False):
        with self.op_lock:
            if key in self.operations and not self.operations[key].done(): return False
            self.operations[key]=self.pool.submit(self.operate,key,action,model,confirmed,on_done,force)
        return True
    def operate(self,key,action,model=None,confirmed=False,on_done=None,force=False):
        ok_result = False
        result_msg = 'Completed'
        try:
            pending={'load':'Model loading','start':'Service starting','start_load':'Starting & loading model','stop':'Service stopping','restart':'Service stopping','unload':'Unloading','probe':'Request pending'}
            self.state.update(key,pending=pending.get(action,'Refreshing'),pending_since=time.time())
            self.state.event(key,dict(type='operation',action=action,status='started',model=model))
            if action in ('refresh','diagnostics'):
                if key in ('cloud','nvidia','openai'):
                    provider_key = 'nvidia' if key in ('nvidia','cloud') else 'openai'
                    self.last[f'{provider_key}_auth']=-1000
                    self.last['cloud_auth']=-1000
                self.last[key+'_management']=-1000
                self.poll(key)
                if key in ('i7','i9','gpu2') and self.state.endpoints[key].get('management'):
                    try:
                        logs=command(self.services.ssh(key)+['journalctl','--user','--no-pager','-u',self.services.unit(key),'-n','25','-o','short-iso'])
                        self.state.event(key,dict(type='service_log',text=logs or 'Journal unavailable'))
                    except Exception: self.state.event(key,dict(type='service_log',text='Journal unavailable'))
                if key=='asus':
                    try:
                        logs=command(['journalctl','--no-pager','-u','ollama.service','-n','25','-o','short-iso'])
                        self.state.event(key,dict(type='service_log',text=logs or 'Journal unavailable'))
                    except Exception: self.state.event(key,dict(type='service_log',text='Journal unavailable'))
                self.state.event(key,dict(type='diagnostics',status=self.state.endpoints[key].get('service')))
                ok_result = True
                result_msg = f'{action.title()} complete'
                return
            if action in ('stop','restart','unload','load'):
                self.poll(key)
                with self.state.lock:
                    ep=dict(self.state.endpoints[key]); tracked=bool(self.state.active[key])
                if not force and (tracked or ep.get('active') is True):
                    raise RuntimeError('Active inference protected; wait for idle before retrying')
                # Safe draining: ensure no active requests before stopping/unloading
                if not force and ep.get('active') is None and not confirmed: raise RuntimeError('Activity unavailable; explicit cancellation confirmation required')
            if action=='start_load' and key=='asus':
                # Start ollama.service if offline, then load selected model into memory
                self.poll('asus')
                if not self.state.endpoints['asus'].get('connected'):
                    ok,reason=self.services.capability('asus')
                    if not ok: raise RuntimeError(reason)
                    self.state.update(key,pending='Service starting')
                    self.services.action('asus','start')
                    for _ in range(30):
                        self.poll('asus')
                        if self.state.endpoints['asus'].get('connected'): break
                        if self.stop_event.wait(1): break
                    else: raise RuntimeError('Ollama service started but API readiness timed out')
                installed=[m['name'] for m in self.request('asus','/api/tags')['models']]
                target_model = model or (installed[0] if installed else self.registry.endpoints['asus'].model)
                if target_model not in installed:
                    raise RuntimeError(f'Model {target_model} is not installed in Ollama')
                self.state.update(key,pending=f'Loading {target_model}')
                self.request('asus','/api/generate',dict(model=target_model,keep_alive='5m',stream=False),120)
                loaded=self.request('asus','/api/ps')['models']
                if not any(m['name']==target_model for m in loaded):
                    raise RuntimeError('Model residency verification failed')
                self.state.event(key,dict(type='model_residency',model=target_model,status='loaded',allocations=loaded))
                result_msg = f'Loaded {target_model}'
            elif action in ('start','stop','restart'):
                ok,reason=self.services.capability(key)
                if not ok: raise RuntimeError(reason)
                if action=='restart':
                    self.services.action(key,'stop')
                    if not self.services.stopped(key): raise RuntimeError('Restart aborted: process termination not verified')
                if action in ('start','restart') and key!='asus':
                    host=urlsplit(self.registry.endpoints[key].url)
                    try:
                        with socket.create_connection((host.hostname,host.port),timeout=2): listening=True
                    except OSError: listening=False
                    if listening: raise RuntimeError('API port is already occupied; refusing to create a duplicate server')
                if action=='restart': self.state.update(key,pending='Service starting')
                self.services.action(key,'start' if action=='restart' else action)
                if action=='stop':
                    if not self.services.stopped(key): raise RuntimeError('Process termination not verified')
                    self.state.event(key,dict(type='service_stopped',status='MainPID=0; allocation release not independently measurable'))
                    result_msg = 'Service stopped'
                else:
                    for _ in range(60):
                        self.poll(key)
                        if self.state.snapshot()['endpoints'][key]['service']=='ready': break
                        self.state.event(key,dict(type='model_loading',status='waiting for authenticated model readiness'))
                        if self.stop_event.wait(2): break
                    else: raise RuntimeError('Service started but model readiness timed out')
                    result_msg = 'Service ready'
            elif action in ('load','unload'):
                installed=self.request('asus','/api/tags')['models']
                if model not in [m['name'] for m in installed]: raise RuntimeError('Select an installed model')
                self.request('asus','/api/generate',dict(model=model,keep_alive=0 if action=='unload' else '5m',stream=False),120)
                loaded=self.request('asus','/api/ps')['models']
                present=any(m['name']==model for m in loaded)
                if present != (action=='load'): raise RuntimeError('Model residency verification failed')
                self.state.event(key,dict(type='model_residency',model=model,status='loaded' if present else 'unloaded',allocations=loaded))
                result_msg = f'Model {"loaded" if present else "unloaded"}'
            elif action=='probe':
                self.probe(key,model)
                result_msg = 'Probe succeeded'
            else: raise ValueError('Unknown action')
            self.poll(key)
            self.state.event(key,dict(type='operation',action=action,status='completed'))
            ok_result = True
        except Exception as exc:
            result_msg = str(exc)
            self.state.event(key,dict(type='operation_error',action=action,error=result_msg))
        finally:
            self.state.update(key,pending=None,pending_since=None)
            if on_done is not None:
                try: on_done(ok_result, result_msg)
                except Exception: pass
    def probe(self,key,model=None,*,limit=12,prompt="Reply with just OK."):
        if not 1<=limit<=128: raise ValueError("Probe limit")
        if key in ('cloud', 'nvidia', 'openai'): raise RuntimeError('Use existing OpenCode cloud authentication; cloud probe not configured')
        ep=self.registry.endpoints[key]; request_id=uuid.uuid4().hex
        if key=='asus':
            model=model or ep.model
            if model not in [m['name'] for m in self.request(key,'/api/tags')['models']]: raise RuntimeError('Probe model is not installed')
            path='/api/generate'; body=dict(model=model,prompt=prompt,stream=True,options=dict(num_predict=limit))
            if model.startswith('gemma'): body['think']=False
        else:
            path='/v1/chat/completions'; body=dict(model=ep.model,messages=[dict(role='user',content=prompt)],max_tokens=limit,stream=True,stream_options=dict(include_usage=True))
        self.state.event(key,dict(type='request_start',request=request_id,model=model or ep.model))
        started=time.monotonic()
        try:
            req=urllib.request.Request(ep.url+path,data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+ep.credential,'Content-Type':'application/json'})
            with self.opener.open(req,timeout=90) as response:
                for line in response:
                    line=line.strip()
                    if line.startswith(b'data:'): line=line[5:].strip()
                    if not line or line==b'[DONE]': continue
                    frame=json.loads(line)
                    text=frame.get('response','')
                    for choice in frame.get('choices',[]): text+=(choice.get('delta') or {}).get('content','') or ''
                    if text: self.state.event(key,dict(type='output_text',text=text,request=request_id))
                    usage=frame.get('usage') or {}
                    tokens=frame.get('eval_count',usage.get('completion_tokens'))
                    prompt=frame.get('prompt_eval_count',usage.get('prompt_tokens'))
                    duration=frame.get('eval_duration')
                    if tokens is not None:
                        rate=tokens/(duration/1e9) if duration else None
                        with self.state.lock: prior=self.state.endpoints[key].get('session_tokens',0)
                        self.state.update(key,last_generated=tokens,last_duration=time.monotonic()-started,session_tokens=prior+tokens,last_prompt_tokens=prompt,last_generation_rate=rate,last_usage_at=time.time())
                        self.state.event(key,dict(type='usage',request=request_id,tokens=tokens,prompt_tokens=prompt,rate=rate))
        finally: self.state.event(key,dict(type='request_end',request=request_id,seconds=time.monotonic()-started))
    def request_session_history(self):
        if time.monotonic()-self.history_at<5 or (self.history_future and not self.history_future.done()): return
        self.history_at=time.monotonic()
        def read():
            path=self.data_dir/'history.sqlite3'
            if not path.exists(): return
            try:
                with sqlite3.connect(f'file:{path}?mode=ro',uri=True) as db:
                    # At most 1800 time buckets per endpoint; peak engagement retained in each.
                    width=max(1.,(time.time()-self.started)/1800)
                    records=db.execute("SELECT data, MAX(COALESCE(json_extract(data,'$.engagement'),-1)) FROM records WHERE kind='sample' AND ts>=? GROUP BY endpoint, CAST((ts-?)/? AS INTEGER) ORDER BY ts",(self.started,self.started,width))
                    self.session_history=[json.loads(r[0]) for r in records]
            except sqlite3.Error: pass
        self.history_future=self.pool.submit(read)

    def _on_cloud_state_change(self, provider_key: str, state: ProviderState):
        """Callback when cloud provider state changes."""
        # Update GUI via state event
        self.state.event('cloud_supervisor', dict(
            type='state_change',
            provider=provider_key,
            state=state.value,
        ))

    def _on_cloud_failover(self, old_provider: str, new_provider: str, reason: str):
        """Callback when failover occurs."""
        self.state.event('cloud_supervisor', dict(
            type='failover',
            from_provider=old_provider,
            to_provider=new_provider,
            reason=reason,
        ))
        # Update opencode.json with new default model
        try:
            opencode_path = self.registry.root / 'opencode.json'
            if opencode_path.exists():
                config = json.loads(opencode_path.read_text())
                if new_provider == 'nvidia':
                    config['model'] = 'nvidia/nvidia/nemotron-3-ultra-550b-a55b'
                elif new_provider == 'openai':
                    config['model'] = 'openai/gpt-6.2-sol'
                tmp = opencode_path.with_suffix('.tmp')
                tmp.write_text(json.dumps(config, indent=2))
                tmp.replace(opencode_path)
        except Exception:
            pass

    def _on_cloud_recovery(self, provider: str):
        """Callback when provider recovers."""
        self.state.event('cloud_supervisor', dict(
            type='recovery',
            provider=provider,
        ))

    def close(self):
        self.stop_event.set()
        if self.thread: self.thread.join(10)
        self.pool.shutdown(wait=True,cancel_futures=True)
