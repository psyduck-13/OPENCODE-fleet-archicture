"""Read only the documented Codex subscription limits, OpenCode active accounts, and classify fleet observations."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time


def find_opencode_binary():
    """Locate the OpenCode CLI binary even under minimal systemd PATH."""
    found = shutil.which('opencode')
    if found:
        return found
    for candidate in (
        Path.home() / '.opencode' / 'bin' / 'opencode',
        Path.home() / '.local' / 'bin' / 'opencode',
        Path('/usr/local/bin/opencode'),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return 'opencode'


def find_codex_binary():
    """Locate the Codex CLI binary (PATH or VSCode ChatGPT extension bundle)."""
    found = shutil.which('codex')
    if found:
        return found
    for candidate in (
        Path.home() / '.local' / 'bin' / 'codex',
        Path('/usr/local/bin/codex'),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    bundled = sorted(
        Path.home().glob('.vscode/extensions/openai.chatgpt-*/bin/*/codex'),
        reverse=True,
    )
    for candidate in bundled:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return 'codex'


def opencode_active_accounts():
    """Read non-secret registered & active account metadata from OpenCode.

    Never returns raw tokens, refresh tokens, or API keys.
    """
    result = {}
    db_path = Path.home() / '.local' / 'share' / 'opencode' / 'opencode.db'
    if db_path.is_file():
        try:
            with sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2) as db:
                rows = db.execute(
                    'SELECT id, integration_id, label, active, value FROM credential ORDER BY active DESC, time_updated DESC'
                ).fetchall()
            for cid, integration_id, label, active, raw_val in rows:
                method = 'stored'
                email = None
                expires = None
                try:
                    parsed = json.loads(raw_val) if raw_val else {}
                    if isinstance(parsed, dict):
                        method = parsed.get('type') or 'stored'
                        expires = parsed.get('expires')
                        meta = parsed.get('metadata') or {}
                        if isinstance(meta, dict):
                            email = meta.get('email')
                except Exception:
                    pass
                entry = dict(
                    id=cid,
                    label=label or integration_id,
                    active=bool(active),
                    method=method,
                    email=email,
                    expires=expires,
                )
                bucket = result.setdefault(integration_id.lower(), {'active': None, 'accounts': []})
                bucket['accounts'].append(entry)
                if entry['active'] and bucket['active'] is None:
                    bucket['active'] = entry
            for bucket in result.values():
                if bucket['active'] is None and bucket['accounts']:
                    bucket['active'] = bucket['accounts'][0]
            if result:
                return result
        except Exception:
            pass

    # Fallback: `opencode auth list --format json`
    try:
        cli = find_opencode_binary()
        proc = subprocess.run(
            [cli, 'auth', 'list', '--format', 'json'],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            items = json.loads(proc.stdout)
            for item in items:
                iid = str(item.get('id', '')).lower()
                conns = item.get('connections') or []
                accounts = [
                    dict(
                        id=c.get('id', ''),
                        label=c.get('label') or iid,
                        active=(idx == 0),
                        method=c.get('method') or 'stored',
                        email=None,
                        expires=None,
                    )
                    for idx, c in enumerate(conns)
                ]
                if accounts:
                    result[iid] = {'active': accounts[0], 'accounts': accounts}
    except Exception:
        pass
    return result


def opencode_live_usage(provider_id: str, window_hours: int = 24):
    """Read real live request/token/tok-s/active metrics for a cloud provider from OpenCode's DB.

    Read-only; never reads message content or secrets.
    """
    out = {
        'active': False,
        'active_count': 0,
        'rate': None,
        'context': None,
        'total_requests': 0,
        'total_tokens': 0,
        'last_ttft_ms': None,
        'last_agent': None,
    }
    db_path = Path.home() / '.local' / 'share' / 'opencode' / 'opencode.db'
    if not db_path.is_file():
        return out
    now_ms = int(time.time() * 1000)
    since_ms = now_ms - int(window_hours * 3600 * 1000)
    active_cutoff_ms = now_ms - 180_000  # 3-minute stale guard for uncompleted turns
    target = provider_id.lower()
    try:
        with sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=1.5) as db:
            rows = db.execute(
                "SELECT time_created, time_updated, data FROM session_message "
                "WHERE type='assistant' AND time_created >= ? ORDER BY time_created DESC LIMIT 500",
                (since_ms,),
            ).fetchall()
        for tc, tu, raw in rows:
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except Exception:
                continue
            model_info = d.get('model') or {}
            pid = str(model_info.get('providerID', '')).lower()
            if pid != target:
                continue
            out['total_requests'] += 1
            toks = d.get('tokens') or {}
            inp = int(toks.get('input', 0) or 0)
            out_t = int(toks.get('output', 0) or 0)
            reas = int(toks.get('reasoning', 0) or 0)
            cache_r = int((toks.get('cache') or {}).get('read', 0) or 0)
            out['total_tokens'] += inp + out_t + reas + cache_r

            tinfo = d.get('time') or {}
            created = tinfo.get('created') or tc
            first_tok = tinfo.get('firstToken')
            streamed = tinfo.get('streamed')
            completed = tinfo.get('completed')
            finish = d.get('finish')

            if not completed and not finish and (tu or created or 0) >= active_cutoff_ms:
                out['active'] = True
                out['active_count'] += 1

            # Capture most recent turn's speed & context (rows are newest-first)
            if out['last_agent'] is None and d.get('agent'):
                out['last_agent'] = d.get('agent')
            if out['context'] is None and (inp + cache_r) > 0:
                out['context'] = inp + cache_r
            if out['rate'] is None and (out_t + reas) > 0 and first_tok:
                end_ms = streamed or completed or tu
                if end_ms and end_ms > first_tok:
                    gen_s = (end_ms - first_tok) / 1000.0
                    if gen_s >= 0.05:
                        out['rate'] = round((out_t + reas) / gen_s, 1)
            if out['last_ttft_ms'] is None and first_tok and created and first_tok >= created:
                out['last_ttft_ms'] = round(first_tok - created, 1)
    except Exception:
        pass
    return out


def limits(data):
    result={}
    for name in ('primary','secondary'):
        window=data.get(name) or {}
        label={300:'5h',10080:'week'}.get(window.get('windowDurationMins'))
        used=window.get('usedPercent')
        if label and isinstance(used,(float,int)):
            rem=max(0,min(100,100-used))
            result[label]=(rem,window.get('resetsAt'))
            result[label+'_used']=max(0,min(100,used))
    credits=data.get('credits') or {}
    result['credits']='unlimited' if credits.get('unlimited') else credits.get('balance')
    if data.get('planType'):
        result['plan']=data.get('planType')
    result['updated']=time.time()
    return result

def codex_usage():
    """
    Poll the OpenAI Codex app-server for account and rate limit info.

    Returns dict with keys: '5h', '5h_used', 'week', 'week_used', 'credits', 'plan',
    'account_email', 'updated' (epoch). Missing windows are omitted (not zeroed).
    """
    messages = [
        dict(id=1, method='initialize', params=dict(clientInfo=dict(name='fleet', title='Fleet', version='1.0'))),
        dict(method='initialized'),  # notification, no id
        dict(id=2, method='account/read', params={}),
        dict(id=3, method='account/rateLimits/read', params={}),
    ]

    codex_bin = find_codex_binary()
    account_info = {}
    rate_limits_result = None

    with subprocess.Popen(
        [codex_bin, 'app-server'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as child:
        try:
            buf = b''
            deadline = time.monotonic() + 15
            stdout_fd = child.stdout.fileno()

            def send_and_recv(msg_id: int | None) -> dict | None:
                """Send a message (if id provided, wait for matching response)."""
                nonlocal buf
                while True:
                    if b'\n' not in buf:
                        remaining = max(0, deadline - time.monotonic())
                        if remaining <= 0:
                            raise TimeoutError("codex app-server timeout")
                        # Use selector + unbuffered os.read so we never block waiting for 65536 bytes / EOF
                        import selectors
                        sel = selectors.DefaultSelector()
                        sel.register(stdout_fd, selectors.EVENT_READ)
                        try:
                            if not sel.select(remaining):
                                raise TimeoutError("codex app-server timeout")
                            chunk = os.read(stdout_fd, 65536)
                        finally:
                            sel.unregister(stdout_fd)
                            sel.close()
                        if not chunk:
                            raise EOFError("codex app-server closed stdout")
                        buf += chunk
                        continue
                    line, buf = buf.split(b'\n', 1)
                    reply = json.loads(line)
                    if msg_id is None:
                        # Notification - no response expected
                        continue
                    if reply.get('id') == msg_id:
                        if 'error' in reply:
                            raise RuntimeError(f"codex RPC error: {reply['error']}")
                        return reply.get('result')
                    # Different id - keep buffering (shouldn't happen with sequential requests)

            # 1. initialize (id=1)
            child.stdin.write(json.dumps(messages[0]).encode() + b'\n')
            child.stdin.flush()
            send_and_recv(1)

            # 2. initialized notification (no id, no response)
            child.stdin.write(json.dumps(messages[1]).encode() + b'\n')
            child.stdin.flush()

            # 3. account/read (id=2)
            child.stdin.write(json.dumps(messages[2]).encode() + b'\n')
            child.stdin.flush()
            acct_result = send_and_recv(2)
            if isinstance(acct_result, dict):
                account_info = acct_result.get('account') or {}

            # 4. account/rateLimits/read (id=3)
            child.stdin.write(json.dumps(messages[3]).encode() + b'\n')
            child.stdin.flush()
            rate_limits_result = send_and_recv(3)

            if not isinstance(rate_limits_result, dict):
                return {}

            data = rate_limits_result

            # Deterministic selection: rateLimits is authoritative default
            # - If rateLimits exists with limitId: only supplement from matching by-id entry
            # - If rateLimits absent/empty: use by-id only if exactly one candidate; otherwise unavailable
            rate_limits = data.get('rateLimits') if isinstance(data.get('rateLimits'), dict) else None
            limits_by_id = data.get('rateLimitsByLimitId') if isinstance(data.get('rateLimitsByLimitId'), dict) else {}

            merged = {}
            if rate_limits:
                merged = dict(rate_limits)
                target_id = rate_limits.get('limitId')
                supplement = limits_by_id.get(target_id) if target_id else None
                if supplement:
                    # Fill missing OR invalid (usedPercent None) windows from matching by-id
                    rl_primary = rate_limits.get('primary')
                    rl_secondary = rate_limits.get('secondary')
                    if (not rl_primary or rl_primary.get('usedPercent') is None) and supplement.get('primary'):
                        merged['primary'] = supplement['primary']
                    if (not rl_secondary or rl_secondary.get('usedPercent') is None) and supplement.get('secondary'):
                        merged['secondary'] = supplement['secondary']
                    if (not rate_limits.get('credits')) and supplement.get('credits'):
                        merged['credits'] = supplement['credits']
                # NO fallback to arbitrary by-id entries when rateLimits exists but no matching target_id
            elif limits_by_id:
                # rateLimits absent/empty: only use by-id if exactly one candidate
                candidates = [e for e in limits_by_id.values() if isinstance(e, dict)]
                if len(candidates) == 1:
                    merged = dict(candidates[0])
                # else: multiple candidates -> unavailable (don't guess)

            limit_obj = merged if merged else None
            out = limits(limit_obj) if limit_obj else {}

            if account_info.get('email'):
                out['account_email'] = account_info['email']
            if account_info.get('planType'):
                out['plan'] = account_info['planType']
            return out

        except (TimeoutError, EOFError, json.JSONDecodeError, RuntimeError, OSError):
            # Any communication error -> return empty (UI shows unavailable)
            return {}
        finally:
            child.terminate()
            try:
                child.wait(2)
            except subprocess.TimeoutExpired:
                child.kill()

def lifecycle(ep,tracked=False):
    if ep.get('pending'): return ep['pending']
    if ep.get('stale'): return 'Telemetry stale'
    if ep.get('api_auth')=='rejected': return 'API authentication failed'
    if ep.get('unit_state')=='failed': return 'Service failed'
    if ep.get('unit_state')=='activating': return 'Service starting'
    if ep.get('unit_state')=='deactivating': return 'Service stopping'
    if not ep.get('connected'):
        if ep.get('unit_state')=='inactive': return 'Service stopped'
        if ep.get('ssh_port')=='reachable' or 'ICMP reachable' in ep.get('overlay',''):
            return 'Host reachable · '+('SSH authentication unavailable' if ep.get('ssh_auth')!='authenticated' else 'API unavailable')
        return 'Host offline or filtered' if ep.get('ssh_port')=='unreachable' else 'Telemetry unavailable'
    if ep.get('active'): return 'Inference active'
    if tracked: return 'Request pending'
    if ep.get('inference_ready'): return 'Model ready'
    return 'Model loading' if 'loading' in ep.get('service','') else 'Running · no model'
