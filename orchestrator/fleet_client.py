"""HTTP client for querying & controlling all 7 ZeroTier Ollama worker node agents."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import selectors
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from orchestrator.state import (
    DEFAULT_STATE_DIR,
    FleetStateStore,
    atomic_write_json,
    load_fleet_config,
    load_json_safe,
    load_masters_config,
    load_node_token,
)


def find_codex_binary() -> str:
    found = shutil.which("codex")
    if found:
        return found
    bundled = sorted(Path.home().glob(".vscode/extensions/openai.chatgpt-*/bin/*/codex"), reverse=True)
    for c in bundled:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return "codex"


def opencode_live_usage(provider_id: str, window_hours: int = 24) -> dict[str, Any]:
    """Read-only live usage (requests, tokens, tok/s, active state) from OpenCode's SQLite DB."""
    out: dict[str, Any] = {
        "active": False,
        "rate": None,
        "total_requests": 0,
        "total_tokens": 0,
    }
    db_path = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    if not db_path.is_file():
        return out
    now_ms = int(time.time() * 1000)
    since_ms = now_ms - int(window_hours * 3600 * 1000)
    active_cutoff = now_ms - 15_000
    target = provider_id.lower()
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)) as db:
            rows = db.execute(
                "SELECT time_created, time_updated, data FROM session_message "
                "WHERE type='assistant' AND time_created >= ? ORDER BY time_created DESC LIMIT 300",
                (since_ms,),
            ).fetchall()
        for tc, tu, raw in rows:
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except Exception:
                continue
            pid = str((d.get("model") or {}).get("providerID", "")).lower()
            if pid != target:
                continue
            out["total_requests"] += 1
            toks = d.get("tokens") or {}
            out["total_tokens"] += (
                int(toks.get("input", 0) or 0)
                + int(toks.get("output", 0) or 0)
                + int(toks.get("reasoning", 0) or 0)
                + int((toks.get("cache") or {}).get("read", 0) or 0)
            )
            tinfo = d.get("time") or {}
            if not tinfo.get("completed") and not d.get("finish") and (tu or tc or 0) >= active_cutoff:
                out["active"] = True
            if out["rate"] is None and tinfo.get("firstToken"):
                end_ms = tinfo.get("streamed") or tinfo.get("completed") or tu
                gen_tok = int(toks.get("output", 0) or 0) + int(toks.get("reasoning", 0) or 0)
                if end_ms and end_ms > tinfo["firstToken"] and gen_tok > 0:
                    gen_s = (end_ms - tinfo["firstToken"]) / 1000.0
                    if gen_s >= 0.05:
                        out["rate"] = round(gen_tok / gen_s, 1)
    except Exception:
        pass
    return out


def opencode_active_context() -> dict[str, str]:
    """Read OpenCode's most recent active agent/mode and provider from opencode.db & model.json."""
    out = {"agent": "", "mode": "", "provider": "", "model": ""}
    db_path = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    if db_path.is_file():
        try:
            with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)) as db:
                row = db.execute(
                    "SELECT data FROM session_message WHERE type='assistant' ORDER BY time_created DESC LIMIT 1"
                ).fetchone()
            if row and row[0]:
                d = json.loads(row[0])
                agent = str(d.get("agent") or "").lower()
                if agent:
                    out["agent"] = agent
                    if "fast" in agent:
                        out["mode"] = "auto-plan"
                    elif "plan" in agent:
                        out["mode"] = "plan"
                    elif "exec" in agent:
                        out["mode"] = "execute"
                    elif "analy" in agent:
                        out["mode"] = "analyze"
                pid = str((d.get("model") or {}).get("providerID") or "").lower()
                mid = str((d.get("model") or {}).get("modelID") or "")
                if pid:
                    out["provider"] = pid
                if mid:
                    out["model"] = mid
        except Exception:
            pass
    if not out["provider"]:
        mpath = Path.home() / ".local" / "state" / "opencode" / "model.json"
        if mpath.is_file():
            try:
                recent = (json.loads(mpath.read_text(encoding="utf-8")).get("recent") or [])
                if recent and isinstance(recent[0], dict):
                    out["provider"] = str(recent[0].get("providerID") or "").lower()
                    out["model"] = str(recent[0].get("modelID") or "")
            except Exception:
                pass
    return out


def sync_master_to_opencode(master_id: str, masters_config_path: Path | None = None) -> tuple[bool, str]:
    """Update ~/.config/opencode/opencode.json so OpenCode uses the Master chosen in the widget."""
    oc_path = Path.home() / ".config" / "opencode" / "opencode.json"
    if not oc_path.is_file():
        return False, "opencode.json not found"
    masters_cfg = load_masters_config(masters_config_path).get("masters", {})
    info = masters_cfg.get(master_id)
    if not info:
        return False, f"Unknown master: {master_id}"
    model_ref = f"{info['provider']}/{info['model']}"
    try:
        cfg = json.loads(oc_path.read_text(encoding="utf-8"))
        cfg["model"] = model_ref
        # Do NOT hardcode per-agent `model` overrides so whichever model the user
        # has selected/flashed in OpenCode always answers for fleet-plan.
        for agent_name in ("fleet-plan", "fleet-assign", "fleet-execute", "fleet-analyze"):
            if isinstance(cfg.get("agents", {}).get(agent_name), dict):
                cfg["agents"][agent_name].pop("model", None)
        tmp = oc_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        tmp.replace(oc_path)
    except Exception as exc:
        return False, str(exc)

    # Also notify running OpenCode server if available (non-blocking)
    for cli in (shutil.which("opencode"), str(Path.home() / ".opencode" / "bin" / "opencode")):
        if cli and Path(cli).is_file():
            try:
                subprocess.Popen([cli, "reload"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                break
            except Exception:
                pass
    return True, f"Synced OpenCode model -> {model_ref}"


def sync_agent_to_opencode(agent_name: str, oc_path: Path | None = None) -> tuple[bool, str]:
    """Update default_agent in ~/.config/opencode/opencode.json so new/reloaded sessions start in that mode."""
    target = Path(oc_path) if oc_path is not None else (Path.home() / ".config" / "opencode" / "opencode.json")
    if agent_name not in ("fleet-plan", "fleet-assign", "fleet-execute", "fleet-analyze"):
        return False, f"Unknown agent: {agent_name}"
    if not target.is_file():
        return False, "opencode.json not found"
    try:
        cfg = json.loads(target.read_text(encoding="utf-8"))
        cfg["default_agent"] = agent_name
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)
    except Exception as exc:
        return False, str(exc)
    return True, f"Default agent -> {agent_name}"


def sync_enabled_endpoints_to_opencode(
    enabled_online: dict[str, bool],
    oc_path: Path | None = None,
    masters_config_path: Path | None = None,
) -> tuple[bool, str]:
    """Keep OpenCode's provider list aligned with enabled endpoints (preserving backups)."""
    target = Path(oc_path) if oc_path is not None else (Path.home() / ".config" / "opencode" / "opencode.json")
    if not target.is_file():
        return False, "opencode.json not found"
    masters_cfg = load_masters_config(masters_config_path).get("masters", {})
    backup_path = DEFAULT_STATE_DIR / "disabled_providers_backup.json"
    backup = load_json_safe(backup_path, {})
    try:
        cfg = json.loads(target.read_text(encoding="utf-8"))
        providers = cfg.setdefault("providers", {})
        for eid in ("deepseek", "nemotron", "openai"):
            info = masters_cfg.get(eid) or {}
            pid = str(info.get("provider") or "").strip()
            if not pid:
                continue
            if enabled_online.get(eid, True):
                if pid not in providers and pid in backup:
                    providers[pid] = backup.pop(pid)
            else:
                if pid in providers:
                    backup[pid] = providers.pop(pid)
        # Write backup safely
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(json.dumps(backup, indent=2) + "\n", encoding="utf-8")
        # If current default model's provider was disabled, switch to an enabled one
        cur_model = str(cfg.get("model") or "")
        cur_pid = cur_model.split("/", 1)[0] if "/" in cur_model else ""
        if cur_pid and cur_pid in backup:
            for eid in ("deepseek", "nemotron", "openai"):
                if enabled_online.get(eid, True):
                    info = masters_cfg.get(eid) or {}
                    if info.get("provider") and info.get("model"):
                        cfg["model"] = f"{info['provider']}/{info['model']}"
                        break
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)
    except Exception as exc:
        return False, str(exc)
    any_online = any(enabled_online.get(k, True) for k in ("nemotron", "openai", "antigravity"))
    if not any_online:
        return True, "No online models enabled — open Configure to enable at least one."
    return True, "Synced enabled endpoints to OpenCode"


def codex_limits() -> dict[str, Any]:
    """Query Codex app-server with unbuffered os.read() so it never deadlocks."""
    codex_bin = find_codex_binary()
    if not shutil.which(codex_bin) and not Path(codex_bin).is_file():
        return {}
    try:
        with subprocess.Popen(
            [codex_bin, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        ) as child:
            try:
                buf = b""
                deadline = time.monotonic() + 10
                fd = child.stdout.fileno()

                def rpc(msg_id: int) -> dict[str, Any] | None:
                    nonlocal buf
                    while True:
                        if b"\n" not in buf:
                            rem = max(0.0, deadline - time.monotonic())
                            if rem <= 0:
                                raise TimeoutError("codex timeout")
                            sel = selectors.DefaultSelector()
                            sel.register(fd, selectors.EVENT_READ)
                            try:
                                if not sel.select(rem):
                                    raise TimeoutError("codex timeout")
                                chunk = os.read(fd, 65536)
                            finally:
                                sel.unregister(fd)
                                sel.close()
                            if not chunk:
                                raise EOFError("codex eof")
                            buf += chunk
                            continue
                        line, buf = buf.split(b"\n", 1)
                        reply = json.loads(line)
                        if reply.get("id") == msg_id:
                            return reply.get("result")

                for msg in (
                    {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "fleet-v2", "title": "Fleet v2", "version": "2.0"}}},
                    {"method": "initialized"},
                ):
                    child.stdin.write(json.dumps(msg).encode() + b"\n")
                    child.stdin.flush()
                rpc(1)
                child.stdin.write(json.dumps({"id": 2, "method": "account/rateLimits/read", "params": {}}).encode() + b"\n")
                child.stdin.flush()
                res = rpc(2) or {}
                rl = res.get("rateLimits") or {}
                out: dict[str, Any] = {}
                for k, label in (("primary", "5h"), ("secondary", "week")):
                    w = rl.get(k) or {}
                    used = w.get("usedPercent")
                    if isinstance(used, (int, float)):
                        out[f"{label}_used"] = max(0, min(100, used))
                        out[f"{label}_avail"] = max(0, min(100, 100 - used))
                return out
            except Exception:
                return {}
            finally:
                child.terminate()
                try:
                    child.wait(2)
                except subprocess.TimeoutExpired:
                    child.kill()
    except Exception:
        return {}


class FleetClient:
    """Queries and controls all registered ZeroTier worker nodes via their node_agent HTTP API."""

    def __init__(
        self,
        fleet_config_path: Path | None = None,
        masters_config_path: Path | None = None,
        state_store: FleetStateStore | None = None,
        token: str | None = None,
    ) -> None:
        self.fleet_config_path = fleet_config_path
        self.masters_config_path = masters_config_path
        self.store = state_store or FleetStateStore(fleet_config_path=fleet_config_path)
        self._explicit_token: str | None = token
        self._token_mtime: float = -1.0
        self.token = token if token is not None else load_node_token(DEFAULT_STATE_DIR)
        self._refresh_token()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._health_lock = threading.Lock()
        self._fail_counts: dict[str, int] = {}
        self._last_good: dict[str, dict[str, Any]] = {}
        self._offline_after_fails = 3
        self._discovered_path = DEFAULT_STATE_DIR / "discovered_nodes.json"
        self._discovered_nodes: dict[str, dict[str, Any]] = self._load_discovered_nodes()
        self._last_discovery_at = 0.0
        self._last_subnet_sweep_at = 0.0

    def _refresh_token(self) -> str:
        if self._explicit_token is not None:
            return self.token
        tok_path = DEFAULT_STATE_DIR / "node.token"
        try:
            mt = tok_path.stat().st_mtime if tok_path.is_file() else 0.0
            if mt != self._token_mtime:
                self._token_mtime = mt
                self.token = load_node_token(DEFAULT_STATE_DIR)
        except OSError:
            pass
        return self.token

    def _load_discovered_nodes(self) -> dict[str, dict[str, Any]]:
        raw = load_json_safe(self._discovered_path, {})
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for ip, info in raw.items():
            if isinstance(info, dict) and info.get("id") and ip:
                out[str(ip)] = info
        return out

    def _save_discovered_nodes(self) -> None:
        try:
            with self._health_lock:
                snapshot = dict(self._discovered_nodes)
            atomic_write_json(self._discovered_path, snapshot)
        except Exception:
            pass

    def _agent_base(self, node: dict[str, Any]) -> str:
        port = int(node.get("agent_port", 9100))
        ip = "127.0.0.1" if node.get("is_local") else str(node.get("ip", "")).strip()
        return f"http://{ip}:{port}" if ip else ""

    def _local_orch_name(self) -> str:
        try:
            for n in load_fleet_config(self.fleet_config_path).get("nodes", []):
                if n.get("is_local") and n.get("name"):
                    return str(n["name"])
        except Exception:
            pass
        return socket.gethostname()

    def _http(self, url: str, method: str = "GET", payload: dict[str, Any] | None = None, timeout: float = 3.0) -> dict[str, Any]:
        headers: dict[str, str] = {"X-Fleet-Orchestrator": self._local_orch_name()}
        tok = self._refresh_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with self._opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def set_master_synced(self, master_id: str) -> tuple[bool, str]:
        self.store.set_master(master_id)
        return sync_master_to_opencode(master_id, self.masters_config_path)

    def get_active_master(self) -> dict[str, Any]:
        state = self.store.read()
        masters_cfg = load_masters_config(self.masters_config_path).get("masters", {})
        mid = state.get("active_master", "deepseek")
        info = dict(masters_cfg.get(mid) or {})
        info["id"] = mid
        info["live_usage"] = opencode_live_usage(info.get("provider", mid))
        return info

    def get_all_masters(self) -> list[dict[str, Any]]:
        masters_cfg = load_masters_config(self.masters_config_path).get("masters", {})
        out: list[dict[str, Any]] = []
        for mid in ("deepseek", "nemotron", "openai"):
            info = dict(masters_cfg.get(mid) or {"id": mid, "label": mid.title(), "provider": mid})
            info["id"] = mid
            info["live_usage"] = opencode_live_usage(info.get("provider", mid))
            out.append(info)
        return out

    def probe_master(self, master_id: str, timeout: float = 5.0) -> dict[str, Any]:
        """Lightweight HTTP connectivity + RTT latency probe for one Master endpoint."""
        masters_cfg = load_masters_config(self.masters_config_path).get("masters", {})
        info = masters_cfg.get(master_id) or {}
        base_url = str(info.get("base_url") or "").rstrip("/")
        if not base_url:
            return {"ok": False, "error": f"No base_url configured for {master_id}"}
        headers = {"Accept": "application/json"}
        api_key = str(info.get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(f"{base_url}/models", headers=headers, method="GET")
        t0 = time.monotonic()
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                rtt = round((time.monotonic() - t0) * 1000, 1)
                return {"ok": True, "http_status": resp.status, "rtt_ms": rtt, "message": f"OK (HTTP {resp.status} · {rtt} ms)"}
        except urllib.error.HTTPError as exc:
            rtt = round((time.monotonic() - t0) * 1000, 1)
            if exc.code in (401, 403) and not api_key:
                # Reachable cloud endpoint using OpenCode OAuth/stored key
                return {"ok": True, "http_status": exc.code, "rtt_ms": rtt, "message": f"Reachable (auth via OpenCode · {rtt} ms)"}
            return {"ok": False, "http_status": exc.code, "rtt_ms": rtt, "error": f"HTTP {exc.code} ({rtt} ms)"}
        except Exception as exc:
            return {"ok": False, "error": f"Unreachable ({type(exc).__name__})"}

    def probe_node(self, node: dict[str, Any], enabled_map: dict[str, bool], timeout: float = 3.5, is_probe: bool = False) -> dict[str, Any]:
        nid = node["id"]
        ip = str(node.get("ip", "")).strip()
        base = self._agent_base(node)
        entry: dict[str, Any] = {
            "id": nid,
            "name": node.get("name", nid),
            "ip": ip,
            "device_id": node.get("device_id", ""),
            "is_local": bool(node.get("is_local")),
            "role": node.get("role", "worker"),
            "agent_url": base,
            "ollama_url": f"http://{'127.0.0.1' if node.get('is_local') else ip}:{int(node.get('ollama_port', 11434))}" if ip or node.get("is_local") else "",
            "enabled_by_user": bool(enabled_map.get(nid, node.get("enabled", False))),
            "online": False,
            "agent_online": False,
            "orchestrator_control_enabled": False,
            "current_user": "",
            "current_task": "",
            "ollama_status": "offline",
            "installed_models": [],
            "loaded_models": [],
            "metrics": {},
            "error": "",
        }
        if not base:
            entry["error"] = "No ZeroTier IP assigned"
            return entry
        try:
            qs = "peers=0&probe=1" if is_probe else "peers=0"
            data = self._http(f"{base}/v1/status?{qs}", timeout=timeout)
            ollama = data.get("ollama") or {}
            claim = data.get("active_claim") or {}
            live_name = str(data.get("node_name") or "").strip()
            entry.update({
                "name": live_name or entry["name"],
                "online": True,
                "agent_online": True,
                "orchestrator_control_enabled": bool(data.get("orchestrator_control_enabled", True)),
                "current_user": claim.get("user", ""),
                "current_task": claim.get("task", ""),
                "ollama_status": ollama.get("service_state", "unknown"),
                "installed_models": list(ollama.get("installed_models") or []),
                "loaded_models": list(ollama.get("loaded_models") or []),
                "metrics": data.get("metrics") or {},
            })
        except urllib.error.HTTPError as exc:
            agent_err = "node_agent HTTP 401 (token mismatch — sync node.token)" if exc.code == 401 else f"node_agent HTTP {exc.code}"
            entry["error"] = agent_err
        except Exception as exc:
            agent_err = f"node_agent {type(exc).__name__}"
            entry["error"] = agent_err

        if not entry["agent_online"] and entry["ollama_url"]:
            # Fallback: try direct Ollama /api/tags + /api/ps so loaded model & Unload still work
            try:
                tags = self._http(f"{entry['ollama_url']}/api/tags", timeout=1.5)
                entry["online"] = True
                entry["ollama_status"] = "active"
                entry["installed_models"] = [m.get("name", "") for m in tags.get("models", []) if m.get("name")]
                try:
                    ps = self._http(f"{entry['ollama_url']}/api/ps", timeout=1.5)
                    entry["loaded_models"] = [m.get("name", "") for m in ps.get("models", []) if m.get("name")]
                except Exception:
                    pass
                entry["error"] = f"{entry['error']} (direct Ollama reachable)"
            except Exception:
                pass
        # Flap protection (hysteresis): require 3 consecutive failed polls before
        # dropping a previously-online node to NotAvailable during transient load/ZeroTier jitter.
        with self._health_lock:
            if entry["online"]:
                self._fail_counts[nid] = 0
                self._last_good[nid] = dict(entry)
                return entry
            fails = self._fail_counts.get(nid, 0) + 1
            self._fail_counts[nid] = fails
            prev = self._last_good.get(nid)
            if prev is not None and fails < self._offline_after_fails:
                cached = dict(prev)
                cached["enabled_by_user"] = entry["enabled_by_user"]
                cached["stale"] = True
                cached["error"] = f"{entry['error']} (retrying {fails}/{self._offline_after_fails})"
                return cached
        return entry

    def _discover_new_nodes(
        self,
        subnet: str,
        known_ips: set[str],
        agent_port: int = 9100,
        ollama_port: int = 11434,
        force_sweep: bool = False,
    ) -> list[dict[str, Any]]:
        """Auto-discover any ZeroTier device running node_agent on :9100 (ARP cache + full /24 sweep)."""
        import ipaddress

        now = time.monotonic()
        with self._health_lock:
            arp_due = force_sweep or (now - self._last_discovery_at) >= 15.0
            sweep_due = force_sweep or (now - self._last_subnet_sweep_at) >= 60.0
            if not arp_due and not sweep_due:
                return [n for ip, n in self._discovered_nodes.items() if ip not in known_ips]
            if arp_due:
                self._last_discovery_at = now
            if sweep_due:
                self._last_subnet_sweep_at = now

        prefix = ".".join(subnet.split("/")[0].split(".")[:3]) + "." if "." in subnet else ""
        if not prefix:
            return []

        cand_ips: list[str] = []
        skip_ips = set(known_ips) | {"127.0.0.1", "0.0.0.0"}
        # 1) Fast ARP / neighbor table check
        if arp_due:
            try:
                cmd = ["arp", "-a"] if os.name == "nt" else ["ip", "-4", "neigh", "show"]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1.5)
                for line in (proc.stdout or "").splitlines():
                    if "FAILED" in line.upper():
                        continue
                    for tok in line.replace("(", " ").replace(")", " ").split():
                        if tok.startswith(prefix) and tok not in skip_ips and tok not in cand_ips:
                            cand_ips.append(tok)
            except Exception:
                pass

        # 2) Full ZeroTier subnet sweep so newly installed nodes appear even before any ARP entry exists
        if sweep_due:
            try:
                net = ipaddress.ip_network(subnet, strict=False)
                if net.num_addresses <= 512:
                    for host in net.hosts():
                        hs = str(host)
                        if hs not in skip_ips and hs not in cand_ips:
                            cand_ips.append(hs)
            except Exception:
                pass

        def _check_health(ip: str) -> dict[str, Any] | None:
            try:
                with self._opener.open(f"http://{ip}:{agent_port}/health", timeout=0.35) as resp:
                    if resp.status != 200:
                        return None
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if not data.get("ok"):
                        return None
                    nid = str(data.get("node_id") or f"zt-{ip.split('.')[-1]}").strip()
                    nname = str(data.get("node_name") or nid).strip()
                    return {
                        "id": nid,
                        "name": nname,
                        "ip": ip,
                        "agent_port": agent_port,
                        "ollama_port": ollama_port,
                        "is_local": False,
                        "role": "worker",
                        "enabled": False,
                        "auto_discovered": True,
                    }
            except Exception:
                return None

        changed = False
        if cand_ips:
            workers = min(48, len(cand_ips))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for res in pool.map(_check_health, cand_ips):
                    if res:
                        with self._health_lock:
                            # Deduplicate by node_id when a discovered node changes IP
                            nid_new = str(res.get("id") or "")
                            if nid_new:
                                stale_ips = [k for k, v in self._discovered_nodes.items() if k != res["ip"] and str(v.get("id") or "") == nid_new]
                                for sip in stale_ips:
                                    self._discovered_nodes.pop(sip, None)
                                    changed = True
                            prev = self._discovered_nodes.get(res["ip"])
                            if prev != res:
                                self._discovered_nodes[res["ip"]] = res
                                changed = True
        if changed:
            self._save_discovered_nodes()
        with self._health_lock:
            return [n for ip, n in self._discovered_nodes.items() if ip not in known_ips]

    def get_all_nodes(self, timeout: float = 3.5, force_discover: bool = False) -> list[dict[str, Any]]:
        cfg = load_fleet_config(self.fleet_config_path)
        nodes = list(cfg.get("nodes", []))
        known_ips = {str(n.get("ip", "")).strip() for n in nodes if n.get("ip")}
        subnet = str(cfg.get("zerotier_subnet") or "10.206.180.0/24")
        agent_port = int(cfg.get("node_agent_port", 9100))
        ollama_port = int(cfg.get("ollama_port", 11434))
        for dnode in self._discover_new_nodes(subnet, known_ips, agent_port, ollama_port, force_sweep=force_discover):
            nodes.append(dnode)
        enabled_map = self.store.read().get("enabled_nodes", {})
        if not nodes:
            return []
        stats_path = DEFAULT_STATE_DIR / "node_stats.json"
        node_stats = load_json_safe(stats_path, {}) if stats_path.is_file() else {}
        if not isinstance(node_stats, dict):
            node_stats = {}
        with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as pool:
            results = list(pool.map(lambda n: self.probe_node(n, enabled_map, timeout), nodes))
        for entry in results:
            st = node_stats.get(str(entry.get("id") or ""))
            if isinstance(st, dict) and st.get("tok_s"):
                entry["tok_s"] = float(st["tok_s"])
                entry["tok_s_at"] = float(st.get("updated_at") or 0.0)
                entry["tok_s_model"] = str(st.get("model") or "")
        return results

    def find_node(self, node_id: str) -> dict[str, Any] | None:
        for n in load_fleet_config(self.fleet_config_path).get("nodes", []):
            if n.get("id") == node_id or n.get("name") == node_id:
                return n
        with self._health_lock:
            for n in self._discovered_nodes.values():
                if n.get("id") == node_id or n.get("name") == node_id or n.get("ip") == node_id:
                    return n
        return None

    def node_action(self, node_id: str, action: str, model: str | None = None, user: str = "orchestrator", task: str = "") -> dict[str, Any]:
        node = self.find_node(node_id)
        if not node:
            return {"ok": False, "error": f"Unknown node: {node_id}"}
        base = self._agent_base(node)
        if not base:
            return {"ok": False, "error": f"Node {node_id} has no ZeroTier IP configured"}
        try:
            if action == "start":
                return self._http(f"{base}/v1/ollama/start", "POST", {"model": model} if model else {}, timeout=120.0)
            if action == "stop":
                return self._http(f"{base}/v1/ollama/stop", "POST", {}, timeout=30.0)
            if action == "switch_model":
                if not model:
                    return {"ok": False, "error": "model is required for switch_model"}
                try:
                    res = self._http(f"{base}/v1/ollama/model", "POST", {"model": model}, timeout=120.0)
                except urllib.error.HTTPError:
                    # Never bypass node_agent auth/lock (401/403) or HTTP errors via direct Ollama
                    raise
                except Exception:
                    # Direct Ollama fallback only when node_agent itself is unreachable
                    ip = "127.0.0.1" if node.get("is_local") else str(node.get("ip", "")).strip()
                    ollama_url = f"http://{ip}:{int(node.get('ollama_port', 11434))}"
                    self._http(f"{ollama_url}/api/generate", "POST", {"model": model, "prompt": "", "keep_alive": "15m", "stream": False}, timeout=120.0)
                    res = {"ok": True, "message": f"Loaded {model} (direct Ollama)"}
                if res.get("ok"):
                    self.store.set_node_model(node["id"], model)
                return res
            if action == "unload_model":
                try:
                    return self._http(f"{base}/v1/ollama/unload", "POST", {"model": model} if model else {}, timeout=30.0)
                except urllib.error.HTTPError:
                    # Never bypass node_agent auth/lock (401/403) or HTTP errors via direct Ollama
                    raise
                except Exception:
                    if not model:
                        return {"ok": False, "error": "model name required for direct Ollama unload"}
                    ip = "127.0.0.1" if node.get("is_local") else str(node.get("ip", "")).strip()
                    ollama_url = f"http://{ip}:{int(node.get('ollama_port', 11434))}"
                    self._http(f"{ollama_url}/api/generate", "POST", {"model": model, "prompt": "", "keep_alive": 0, "stream": False}, timeout=30.0)
                    return {"ok": True, "message": f"Unloaded {model} (direct Ollama)"}
            if action == "claim":
                return self._http(f"{base}/v1/claim", "POST", {"user": user, "task": task}, timeout=5.0)
            if action == "release":
                return self._http(f"{base}/v1/release", "POST", {}, timeout=5.0)
            return {"ok": False, "error": f"Unsupported action: {action}"}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                return json.loads(body)
            except Exception:
                return {"ok": False, "error": f"HTTP {exc.code}: {body[:200]}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
