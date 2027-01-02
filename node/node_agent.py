#!/usr/bin/env python3
"""Zero-dependency Node Agent daemon for every Ollama worker laptop (Lenovo i9, i7, ASUS, etc.).

Exposes a small ZeroTier-bound HTTP API (default port 9100) for:
  - Live telemetry: online status, ollama.service state, installed & loaded models,
    CPU %, RAM usage, Ollama process RSS/CPU, GPU/VRAM (via nvidia-smi when present),
    active user/task, and orchestrator_control_enabled flag.
  - Peer visibility: pings/probes all 7 ZeroTier devices defined in fleet.json so every
    node widget can display who is online and active.
  - Safe remote control (blocked with HTTP 403 when node owner disables orchestrator control):
      POST /v1/ollama/start   (optional: {"model": "..."})
      POST /v1/ollama/stop    (unloads resident models then stops ollama.service)
      POST /v1/ollama/model   (switches/loads desired model, unloading others first)
      POST /v1/claim          (mark which orchestrator/user/task is currently using the node)
      POST /v1/release        (clear current usage claim)
  - Local-only toggle (loopback only, no remote unlock possible):
      POST /v1/control        ({"orchestrator_control_enabled": true|false})
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any

IS_WINDOWS = os.name == "nt"


def _find_ollama_bin() -> str | None:
    found = shutil.which("ollama")
    if found:
        return found
    if IS_WINDOWS:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cand = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
            if cand.is_file():
                return str(cand)
        prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        cand2 = Path(prog) / "Ollama" / "ollama.exe"
        if cand2.is_file():
            return str(cand2)
    return None

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator.state import (
    DEFAULT_STATE_DIR,
    atomic_write_json,
    load_fleet_config,
    load_json_safe,
    load_node_token,
)


def _run_cmd(args: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


class SystemMetricsCollector:
    """Zero-dependency Linux /proc + Windows ctypes + nvidia-smi metrics collector."""

    def __init__(self) -> None:
        self._prev_cpu: tuple[int, int] | None = None
        self._lock = threading.Lock()

    def _win_cpu_times(self) -> tuple[int, int] | None:
        try:
            class _FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

            def _ft(ft: _FILETIME) -> int:
                return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

            idle_ft, kernel_ft, user_ft = _FILETIME(), _FILETIME(), _FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle_ft), ctypes.byref(kernel_ft), ctypes.byref(user_ft)):
                return None
            idle = _ft(idle_ft)
            total = _ft(kernel_ft) + _ft(user_ft)
            return idle, total
        except Exception:
            return None

    def cpu_percent(self) -> float:
        if IS_WINDOWS:
            sample = self._win_cpu_times()
            if not sample:
                return 0.0
            idle, total = sample
            with self._lock:
                if self._prev_cpu is None:
                    self._prev_cpu = (idle, total)
                    return 0.0
                prev_idle, prev_total = self._prev_cpu
                self._prev_cpu = (idle, total)
            dt = total - prev_total
            di = idle - prev_idle
            if dt <= 0:
                return 0.0
            return round(max(0.0, min(100.0, 100.0 * (1.0 - di / dt))), 1)
        try:
            line = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
            parts = [int(x) for x in line.split()[1:8]]
            idle = parts[3] + parts[4]
            total = sum(parts)
            with self._lock:
                if self._prev_cpu is None:
                    self._prev_cpu = (idle, total)
                    return 0.0
                prev_idle, prev_total = self._prev_cpu
                self._prev_cpu = (idle, total)
            dt = total - prev_total
            di = idle - prev_idle
            if dt <= 0:
                return 0.0
            return round(max(0.0, min(100.0, 100.0 * (1.0 - di / dt))), 1)
        except Exception:
            return 0.0

    def ram_info(self) -> dict[str, Any]:
        if IS_WINDOWS:
            try:
                class _MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", ctypes.c_uint32),
                        ("dwMemoryLoad", ctypes.c_uint32),
                        ("ullTotalPhys", ctypes.c_uint64),
                        ("ullAvailPhys", ctypes.c_uint64),
                        ("ullTotalPageFile", ctypes.c_uint64),
                        ("ullAvailPageFile", ctypes.c_uint64),
                        ("ullTotalVirtual", ctypes.c_uint64),
                        ("ullAvailVirtual", ctypes.c_uint64),
                        ("ullAvailExtendedVirtual", ctypes.c_uint64),
                    ]
                ms = _MEMORYSTATUSEX()
                ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
                if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                    return {"total_gb": 0.0, "used_gb": 0.0, "percent": 0.0}
                total = int(ms.ullTotalPhys)
                used = max(0, total - int(ms.ullAvailPhys))
                pct = round(100.0 * used / total, 1) if total > 0 else 0.0
                return {
                    "total_gb": round(total / (1024**3), 2),
                    "used_gb": round(used / (1024**3), 2),
                    "percent": pct,
                }
            except Exception:
                return {"total_gb": 0.0, "used_gb": 0.0, "percent": 0.0}
        info: dict[str, int] = {}
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                toks = v.strip().split()
                if toks and toks[0].isdigit():
                    info[k] = int(toks[0]) * 1024  # kB -> bytes
        except Exception:
            return {"total_gb": 0.0, "used_gb": 0.0, "percent": 0.0}
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        used = max(0, total - avail)
        pct = round(100.0 * used / total, 1) if total > 0 else 0.0
        return {
            "total_gb": round(total / (1024**3), 2),
            "used_gb": round(used / (1024**3), 2),
            "percent": pct,
        }

    def ollama_process_stats(self) -> dict[str, Any]:
        """Aggregate RSS & CPU% for ollama / llama-server runner processes."""
        if IS_WINDOWS:
            rc, out, _ = _run_cmd(["tasklist", "/FI", "IMAGENAME eq ollama.exe", "/FO", "CSV", "/NH"], timeout=2.5)
            if rc != 0 or not out or "ollama.exe" not in out.lower():
                return {"cpu_percent": 0.0, "ram_gb": 0.0, "running": False}
            ram_kb = 0
            for line in out.splitlines():
                parts = [p.strip().strip('"') for p in line.split('","')]
                if len(parts) >= 5 and "ollama" in parts[0].lower():
                    digits = "".join(ch for ch in parts[4] if ch.isdigit())
                    if digits:
                        ram_kb += int(digits)
            return {"cpu_percent": 0.0, "ram_gb": round(ram_kb / (1024**2), 2), "running": True}
        rc, out, _ = _run_cmd(["ps", "-C", "ollama,ollama_llama_server", "-o", "pcpu=,rss="], timeout=2.5)
        if rc != 0 or not out:
            return {"cpu_percent": 0.0, "ram_gb": 0.0, "running": False}
        cpu = 0.0
        rss_kb = 0
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                try:
                    cpu += float(parts[0])
                    rss_kb += int(parts[1])
                except ValueError:
                    pass
        return {
            "cpu_percent": round(cpu, 1),
            "ram_gb": round(rss_kb / (1024**2), 2),
            "running": True,
        }

    def gpu_info(self) -> dict[str, Any]:
        if not shutil.which("nvidia-smi"):
            return {"available": False, "name": "", "util_percent": 0.0, "vram_used_gb": 0.0, "vram_total_gb": 0.0, "vram_percent": 0.0, "temp_c": None}
        rc, out, _ = _run_cmd(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            timeout=3.0,
        )
        if rc != 0 or not out:
            return {"available": False, "name": "", "util_percent": 0.0, "vram_used_gb": 0.0, "vram_total_gb": 0.0, "vram_percent": 0.0, "temp_c": None}
        first = out.splitlines()[0].split(",")
        if len(first) < 4:
            return {"available": False, "name": "", "util_percent": 0.0, "vram_used_gb": 0.0, "vram_total_gb": 0.0, "vram_percent": 0.0, "temp_c": None}
        name = first[0].strip()
        try:
            util = float(first[1].strip())
            used_mb = float(first[2].strip())
            total_mb = float(first[3].strip())
            temp_c = float(first[4].strip()) if len(first) >= 5 and first[4].strip() else None
        except ValueError:
            return {"available": False, "name": name, "util_percent": 0.0, "vram_used_gb": 0.0, "vram_total_gb": 0.0, "vram_percent": 0.0, "temp_c": None}
        return {
            "available": True,
            "name": name,
            "util_percent": round(util, 1),
            "vram_used_gb": round(used_mb / 1024.0, 2),
            "vram_total_gb": round(total_mb / 1024.0, 2),
            "vram_percent": round(100.0 * used_mb / total_mb, 1) if total_mb > 0 else 0.0,
            "temp_c": round(temp_c, 1) if temp_c is not None else None,
        }

    def cpu_temp_c(self) -> float | None:
        temps: list[float] = []
        for p in sorted(Path("/sys/class/thermal").glob("thermal_zone*/temp")):
            try:
                raw = int(p.read_text(encoding="utf-8").strip())
                c = raw / 1000.0 if raw > 200 else float(raw)
                if 5.0 <= c <= 120.0:
                    temps.append(c)
            except Exception:
                continue
        return round(max(temps), 1) if temps else None

    def collect(self) -> dict[str, Any]:
        gpu = self.gpu_info()
        cpu_t = self.cpu_temp_c()
        temp_vals = [v for v in (cpu_t, gpu.get("temp_c")) if isinstance(v, (int, float))]
        return {
            "cpu_percent": self.cpu_percent(),
            "ram": self.ram_info(),
            "gpu": gpu,
            "cpu_temp_c": cpu_t,
            "temp_c": max(temp_vals) if temp_vals else None,
            "ollama_proc": self.ollama_process_stats(),
        }


class NodeController:
    """Manages local Ollama lifecycle, model switching, orchestrator lock, and peer discovery."""

    def __init__(
        self,
        node_id: str,
        node_name: str,
        ollama_url: str = "http://127.0.0.1:11434",
        fallback_ollama_urls: list[str] | None = None,
        state_dir: Path = DEFAULT_STATE_DIR,
        fleet_config_path: Path | None = None,
        token: str = "",
        dry_run_systemctl: bool = False,
    ) -> None:
        self.node_id = node_id
        self.node_name = node_name
        self.ollama_url = ollama_url.rstrip("/")
        cands = [self.ollama_url] + [u.rstrip("/") for u in (fallback_ollama_urls or []) if u]
        self._ollama_candidates: list[str] = list(dict.fromkeys(cands))
        self.state_dir = Path(state_dir)
        self.node_state_path = self.state_dir / f"node-{node_id}.json"
        self.fleet_config_path = fleet_config_path
        self.token = token
        self.dry_run_systemctl = dry_run_systemctl
        self.metrics = SystemMetricsCollector()
        self._lock = threading.RLock()
        self._ollama_op_lock = threading.RLock()
        self._peers_lock = threading.Lock()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        saved = load_json_safe(self.node_state_path)
        self.orchestrator_control_enabled: bool = bool(saved.get("orchestrator_control_enabled", True))
        self.active_claim: dict[str, Any] | None = saved.get("active_claim") or None
        self._peers_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._orchestrators: dict[str, dict[str, Any]] = {}

    _CLAIM_TTL_S = 1800.0  # 30 minutes

    def _prune_expired_claim(self) -> None:
        with self._lock:
            claim = self.active_claim
            if not isinstance(claim, dict):
                return
            since = claim.get("since")
            if isinstance(since, (int, float)) and (time.time() - float(since)) > self._CLAIM_TTL_S:
                self.active_claim = None
                try:
                    self._persist_local()
                except Exception:
                    pass

    def record_orchestrator(self, ip: str, name: str = "", action: str = "poll") -> None:
        if str(name or "").strip() == "peer-probe":
            return
        clean_ip = str(ip or "").strip()
        is_loopback = not clean_ip or clean_ip in ("127.0.0.1", "::1", "localhost") or clean_ip.startswith("::ffff:127.")
        # Ignore routine loopback status polls from the local node widget itself,
        # but DO record deliberate orchestrator actions (probe/claim/start/stop/load/unload)
        if is_loopback and action == "poll":
            return
        if is_loopback and not name:
            return
        if clean_ip.startswith("::ffff:"):
            clean_ip = clean_ip.split("::ffff:", 1)[1]
        now = time.time()
        resolved_name = ""
        try:
            for n in load_fleet_config(self.fleet_config_path).get("nodes", []):
                if str(n.get("ip", "")).strip() == clean_ip and n.get("name"):
                    resolved_name = str(n["name"])
                    break
        except Exception:
            pass
        if not resolved_name:
            resolved_name = str(name or "").strip()
        with self._lock:
            entry = self._orchestrators.get(clean_ip) or {
                "ip": clean_ip,
                "name": resolved_name or clean_ip,
                "requests": 0,
                "last_action": action,
                "last_action_at": 0.0,
                "last_seen": now,
            }
            if resolved_name:
                entry["name"] = resolved_name
            entry["last_seen"] = now
            entry["requests"] = int(entry.get("requests", 0)) + 1
            if action != "poll":
                entry["last_action"] = action
                entry["last_action_at"] = now
                if action == "probe":
                    entry["last_probe_at"] = now
            elif not entry.get("last_action"):
                entry["last_action"] = "poll"
            self._orchestrators[clean_ip] = entry
            # Prune stale orchestrators (>60s)
            stale = [k for k, v in self._orchestrators.items() if (now - float(v.get("last_seen", 0.0))) > 60.0]
            for k in stale:
                self._orchestrators.pop(k, None)

    def connected_orchestrators(self) -> list[dict[str, Any]]:
        self._prune_expired_claim()
        now = time.time()
        claim = self.active_claim or {}
        claim_ip = str(claim.get("ip") or "").strip()
        claim_user = str(claim.get("user") or "").strip()
        claim_task = str(claim.get("task") or "").strip()
        out: list[dict[str, Any]] = []
        with self._lock:
            stale = [k for k, v in self._orchestrators.items() if (now - float(v.get("last_seen", 0.0))) > 60.0]
            for k in stale:
                self._orchestrators.pop(k, None)
            for ip, v in self._orchestrators.items():
                ago = max(0.0, now - float(v.get("last_seen", now)))
                claimed = bool(claim_ip and claim_ip == ip)
                probing = (now - float(v.get("last_probe_at", 0.0))) < 4.0
                recent_action = (now - float(v.get("last_action_at", 0.0))) < 12.0 and v.get("last_action") not in ("poll", "release")
                out.append({
                    "ip": ip,
                    "name": str(v.get("name") or claim_user or ip),
                    "last_seen": float(v.get("last_seen", now)),
                    "ago_s": round(ago, 1),
                    "last_action": str(v.get("last_action") or "poll"),
                    "requests": int(v.get("requests", 0)),
                    "claimed": claimed,
                    "probing": probing,
                    "task": claim_task if claimed else "",
                    "active": claimed or probing or recent_action,
                })
        out.sort(key=lambda x: (0 if x["active"] else 1, x["ago_s"], x["name"].lower()))
        return out

    def _persist_local(self) -> None:
        atomic_write_json(
            self.node_state_path,
            {
                "node_id": self.node_id,
                "orchestrator_control_enabled": self.orchestrator_control_enabled,
                "active_claim": self.active_claim,
                "updated_at": time.time(),
            },
        )

    def _ollama_get(self, path: str, timeout: float = 2.0) -> dict[str, Any] | None:
        for base in list(dict.fromkeys([self.ollama_url] + self._ollama_candidates)):
            req = urllib.request.Request(base + path, method="GET")
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    self.ollama_url = base
                    return data
            except Exception:
                continue
        return None

    def _ollama_post(self, path: str, payload: dict[str, Any], timeout: float = 90.0) -> tuple[bool, str]:
        last_err = "Ollama unreachable"
        for base in list(dict.fromkeys([self.ollama_url] + self._ollama_candidates)):
            req = urllib.request.Request(
                base + path,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    resp.read()
                    self.ollama_url = base
                    return True, f"HTTP {resp.status}"
            except urllib.error.HTTPError as exc:
                return False, f"HTTP {exc.code}: {exc.reason}"
            except Exception as exc:
                last_err = str(exc)
                continue
        return False, last_err

    def ollama_service_state(self) -> str:
        if self.dry_run_systemctl:
            return "active"
        # Trust live HTTP reachability first so manually started `ollama serve` or user units show RUNNING
        if self._ollama_get("/api/tags", timeout=1.0) is not None:
            return "active"
        if IS_WINDOWS:
            return "inactive"
        rc, out, _ = _run_cmd(["systemctl", "is-active", "ollama.service"], timeout=2.5)
        if out in ("active", "activating", "deactivating", "failed"):
            return out
        return "inactive" if rc != 0 else "unknown"

    def ollama_models(self) -> tuple[list[str], list[str]]:
        tags = self._ollama_get("/api/tags", timeout=2.0) or {}
        ps = self._ollama_get("/api/ps", timeout=2.0) or {}
        installed = [m.get("name", "") for m in tags.get("models", []) if m.get("name")]
        loaded = [m.get("name", "") for m in ps.get("models", []) if m.get("name")]
        return installed, loaded

    def set_orchestrator_control(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self.orchestrator_control_enabled = bool(enabled)
            if not self.orchestrator_control_enabled:
                self.active_claim = None
            self._persist_local()
            return {"ok": True, "orchestrator_control_enabled": self.orchestrator_control_enabled}

    def claim(self, user: str, task: str = "", ip: str = "") -> dict[str, Any]:
        with self._lock:
            if not self.orchestrator_control_enabled:
                return {"ok": False, "error": "Orchestrator control is disabled on this node"}
            self.active_claim = {
                "user": str(user or "orchestrator"),
                "ip": str(ip or ""),
                "task": str(task or ""),
                "since": time.time(),
            }
            self._persist_local()
            return {"ok": True, "active_claim": self.active_claim}

    def release(self) -> dict[str, Any]:
        with self._lock:
            self.active_claim = None
            self._persist_local()
            return {"ok": True}

    def _systemctl(self, action: str) -> tuple[bool, str]:
        if self.dry_run_systemctl:
            return True, f"dry-run {action}"
        if IS_WINDOWS:
            return False, "systemd not available on Windows"
        systemctl_bin = shutil.which("systemctl") or "/usr/bin/systemctl"
        rc, out, err = _run_cmd(["sudo", "-n", systemctl_bin, action, "ollama.service"], timeout=30.0)
        if rc == 0:
            return True, out or f"{action} ok"
        return False, err or out or f"systemctl {action} failed"

    def unload_model(self, model: str) -> tuple[bool, str]:
        with self._ollama_op_lock:
            return self._ollama_post("/api/generate", {"model": model, "prompt": "", "keep_alive": 0, "stream": False}, timeout=30.0)

    def load_model(self, model: str) -> tuple[bool, str]:
        model = model.strip()
        if not model:
            return False, "Model name is required"
        with self._ollama_op_lock:
            _, loaded = self.ollama_models()
            for existing in loaded:
                if existing != model:
                    self._ollama_post("/api/generate", {"model": existing, "prompt": "", "keep_alive": 0, "stream": False}, timeout=30.0)
            return self._ollama_post(
                "/api/generate",
                {"model": model, "prompt": "", "keep_alive": "15m", "stream": False},
                timeout=120.0,
            )

    def start_ollama(self, model: str | None = None) -> dict[str, Any]:
        with self._ollama_op_lock:
            return self._start_ollama_locked(model)

    def _start_ollama_locked(self, model: str | None = None) -> dict[str, Any]:
        # Already reachable? Nothing to start!
        if self._ollama_get("/api/tags", timeout=1.0) is not None:
            ok, msg = True, "already running"
        else:
            ok, msg = self._systemctl("start")
            # Wait briefly for systemd service API
            if ok and not self.dry_run_systemctl:
                for _ in range(10):
                    if self._ollama_get("/api/tags", timeout=1.0) is not None:
                        break
                    time.sleep(0.4)
            # Fallback: spawn `ollama serve` directly if systemd failed or didn't respond (primary path on Windows)
            if (not ok or (not self.dry_run_systemctl and self._ollama_get("/api/tags", timeout=1.0) is None)) and not self.dry_run_systemctl:
                ollama_bin = _find_ollama_bin()
                if ollama_bin:
                    log_fh = None
                    try:
                        log_dir = Path.home() / ".cache"
                        log_dir.mkdir(parents=True, exist_ok=True)
                        log_fh = (log_dir / "fleet-ollama-serve.log").open("ab")
                        popen_kw: dict[str, Any] = {
                            "stdin": subprocess.DEVNULL,
                            "stdout": log_fh,
                            "stderr": log_fh,
                        }
                        if IS_WINDOWS:
                            popen_kw["creationflags"] = (
                                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                            )
                            env = dict(os.environ)
                            env.setdefault("OLLAMA_HOST", "0.0.0.0:11434")
                            popen_kw["env"] = env
                        else:
                            popen_kw["start_new_session"] = True
                        subprocess.Popen([ollama_bin, "serve"], **popen_kw)
                        log_fh.close()
                        log_fh = None
                        for _ in range(15):
                            if self._ollama_get("/api/tags", timeout=1.0) is not None:
                                ok, msg = True, "started ollama serve"
                                break
                            time.sleep(0.4)
                        else:
                            ok, msg = False, "ollama serve launched but did not respond on :11434"
                    except Exception as exc:
                        ok, msg = False, f"Failed to launch ollama serve: {exc}"
                    finally:
                        if log_fh is not None:
                            try:
                                log_fh.close()
                            except Exception:
                                pass
        if not ok:
            return {"ok": False, "error": msg}
        load_msg = ""
        if model:
            lok, lmsg = self.load_model(model)
            if not lok:
                return {"ok": False, "error": f"Ollama started, but failed to load {model}: {lmsg}"}
            load_msg = f" & loaded {model}"
        return {"ok": True, "message": f"Ollama started ({msg}){load_msg}"}

    def stop_ollama(self) -> dict[str, Any]:
        with self._ollama_op_lock:
            return self._stop_ollama_locked()

    def _stop_ollama_locked(self) -> dict[str, Any]:
        _, loaded = self.ollama_models()
        for m in loaded:
            self._ollama_post("/api/generate", {"model": m, "prompt": "", "keep_alive": 0, "stream": False}, timeout=30.0)
        ok, msg = self._systemctl("stop")
        if not self.dry_run_systemctl:
            if IS_WINDOWS:
                _run_cmd(["taskkill", "/IM", "ollama.exe", "/F", "/T"], timeout=5.0)
                _run_cmd(["taskkill", "/IM", "ollama app.exe", "/F", "/T"], timeout=5.0)
            else:
                # Also terminate any manually spawned `ollama serve` process
                _run_cmd(["pkill", "-TERM", "-f", "ollama serve"], timeout=3.0)
            time.sleep(0.3)
            still_up = self._ollama_get("/api/tags", timeout=0.8) is not None
            if not still_up:
                ok = True
            elif not ok:
                return {"ok": False, "error": msg or "Ollama is still running"}
        if not ok:
            return {"ok": False, "error": msg}
        with self._lock:
            self.active_claim = None
            self._persist_local()
        return {"ok": True, "message": "Ollama stopped"}

    def probe_peers(self, max_age_s: float = 8.0) -> list[dict[str, Any]]:
        self._prune_expired_claim()
        now = time.monotonic()
        with self._peers_lock:
            cached_at, cached = self._peers_cache
            if cached and (now - cached_at) < max_age_s:
                return list(cached)
        cfg = load_fleet_config(self.fleet_config_path)
        nodes = cfg.get("nodes", [])

        def _check(node: dict[str, Any]) -> dict[str, Any]:
            nid = node.get("id", "")
            ip = str(node.get("ip", "")).strip()
            port = int(node.get("agent_port", cfg.get("node_agent_port", 9100)))
            entry = {
                "id": nid,
                "name": node.get("name", nid),
                "ip": ip,
                "online": False,
                "current_user": "",
                "loaded_model": "",
                "ollama_status": "unknown",
                "orchestrator_control_enabled": None,
            }
            if nid == self.node_id:
                svc = self.ollama_service_state()
                _, loaded = self.ollama_models() if svc == "active" else ([], [])
                entry.update({
                    "online": True,
                    "ollama_status": svc,
                    "loaded_model": loaded[0] if loaded else "",
                    "current_user": (self.active_claim or {}).get("user", ""),
                    "orchestrator_control_enabled": self.orchestrator_control_enabled,
                })
                return entry
            if not ip:
                return entry
            headers = {"X-Fleet-Orchestrator": "peer-probe"}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            req = urllib.request.Request(f"http://{ip}:{port}/v1/status?peers=0", headers=headers, method="GET")
            try:
                with self._opener.open(req, timeout=1.5) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                entry.update({
                    "online": True,
                    "ollama_status": data.get("ollama", {}).get("service_state", "unknown"),
                    "loaded_model": (data.get("ollama", {}).get("loaded_models") or [""])[0],
                    "current_user": (data.get("active_claim") or {}).get("user", ""),
                    "orchestrator_control_enabled": data.get("orchestrator_control_enabled"),
                })
            except Exception:
                # Fallback: ICMP ping check so devices without node_agent still show online/offline
                ping_cmd = ["ping", "-n", "1", "-w", "1000", ip] if IS_WINDOWS else ["ping", "-n", "-c", "1", "-W", "1", ip]
                rc, _, _ = _run_cmd(ping_cmd, timeout=1.5)
                entry["online"] = rc == 0
            return entry

        if not nodes:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(nodes))) as pool:
            peers = list(pool.map(_check, nodes))
        with self._peers_lock:
            self._peers_cache = (now, peers)
        return list(peers)

    def status_snapshot(self, include_peers: bool = True) -> dict[str, Any]:
        self._prune_expired_claim()
        # Avoid calling /api/tags twice: fetch once and derive service_state from it
        if self.dry_run_systemctl:
            svc = "active"
            installed, loaded = self.ollama_models()
        else:
            tags = self._ollama_get("/api/tags", timeout=1.5)
            if tags is not None:
                svc = "active"
                ps = self._ollama_get("/api/ps", timeout=1.5) or {}
                installed = [m.get("name", "") for m in tags.get("models", []) if m.get("name")]
                loaded = [m.get("name", "") for m in ps.get("models", []) if m.get("name")]
            else:
                installed, loaded = [], []
                if IS_WINDOWS:
                    svc = "inactive"
                else:
                    rc, out, _ = _run_cmd(["systemctl", "is-active", "ollama.service"], timeout=2.5)
                    svc = out if out in ("active", "activating", "deactivating", "failed") else ("inactive" if rc != 0 else "unknown")
        return {
            "node_id": self.node_id,
            "node_name": self.node_name,
            "online": True,
            "timestamp": time.time(),
            "orchestrator_control_enabled": self.orchestrator_control_enabled,
            "active_claim": self.active_claim,
            "ollama": {
                "service_state": svc,
                "url": self.ollama_url,
                "installed_models": installed,
                "loaded_models": loaded,
            },
            "metrics": self.metrics.collect(),
            "orchestrators": self.connected_orchestrators(),
            "peers": self.probe_peers() if include_peers else [],
        }


def make_handler(ctrl: NodeController):
    class NodeHandler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _is_loopback(self) -> bool:
            ip = self.client_address[0] if self.client_address else ""
            if ip.startswith("::ffff:"):
                ip = ip.split("::ffff:", 1)[1]
            return ip in ("127.0.0.1", "::1")

        def _authorized(self) -> bool:
            if self._is_loopback():
                return True
            # Fail closed for remote callers when no shared token is configured.
            if not ctrl.token:
                return False
            auth = self.headers.get("Authorization", "")
            return hmac.compare_digest(auth, f"Bearer {ctrl.token}")

        def _loopback_csrf_ok(self) -> bool:
            if not self._is_loopback():
                return True
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and not (
                origin.startswith("http://127.0.0.1")
                or origin.startswith("http://localhost")
                or origin.startswith("http://[::1]")
            ):
                return False
            ctype = (self.headers.get("Content-Type") or "").strip().lower()
            has_ctrl_hdr = self.headers.get("X-Fleet-Control", "") == "1"
            if origin and not has_ctrl_hdr and "application/json" not in ctype:
                return False
            if ctype and "application/json" not in ctype and not has_ctrl_hdr:
                return False
            return True

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 65536))
            return json.loads(raw.decode("utf-8")) if raw else {}

        def _require_orch_enabled(self) -> bool:
            if self._is_loopback():
                return True
            if not ctrl.orchestrator_control_enabled:
                self._send_json(403, {"ok": False, "error": "Orchestrator control is disabled by the node owner"})
                return False
            return True

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(200, {"ok": True, "node_id": ctrl.node_id, "node_name": ctrl.node_name})
                return
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return
            if path == "/v1/status":
                peer_ip = self.client_address[0] if self.client_address else ""
                act = "probe" if "probe=1" in self.path else "poll"
                ctrl.record_orchestrator(peer_ip, self.headers.get("X-Fleet-Orchestrator", ""), action=act)
                include_peers = "peers=0" not in self.path
                self._send_json(200, ctrl.status_snapshot(include_peers=include_peers))
                return
            self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return
            if not self._loopback_csrf_ok():
                self._send_json(403, {"ok": False, "error": "Cross-origin or non-JSON loopback POST rejected"})
                return
            try:
                body = self._read_json()
            except Exception:
                self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                return

            if path == "/v1/control":
                if not self._is_loopback():
                    self._send_json(403, {"ok": False, "error": "Orchestrator lock can only be toggled locally on the node"})
                    return
                res = ctrl.set_orchestrator_control(bool(body.get("orchestrator_control_enabled", True)))
                self._send_json(200, res)
                return

            if path == "/v1/claim":
                peer_ip = self.client_address[0] if self.client_address else ""
                if peer_ip.startswith("::ffff:"):
                    peer_ip = peer_ip.split("::ffff:", 1)[1]
                orch_name = self.headers.get("X-Fleet-Orchestrator", "") or str(body.get("user", "orchestrator"))
                ctrl.record_orchestrator(peer_ip, orch_name, action="claim")
                res = ctrl.claim(str(body.get("user", "orchestrator")), str(body.get("task", "")), peer_ip)
                self._send_json(200 if res["ok"] else 403, res)
                return

            if path == "/v1/release":
                if not self._require_orch_enabled():
                    return
                peer_ip = self.client_address[0] if self.client_address else ""
                ctrl.record_orchestrator(peer_ip, self.headers.get("X-Fleet-Orchestrator", ""), action="release")
                self._send_json(200, ctrl.release())
                return

            if path == "/v1/ollama/start":
                if not self._require_orch_enabled():
                    return
                peer_ip = self.client_address[0] if self.client_address else ""
                ctrl.record_orchestrator(peer_ip, self.headers.get("X-Fleet-Orchestrator", ""), action="start")
                res = ctrl.start_ollama(body.get("model"))
                self._send_json(200 if res["ok"] else 500, res)
                return

            if path == "/v1/ollama/stop":
                if not self._require_orch_enabled():
                    return
                peer_ip = self.client_address[0] if self.client_address else ""
                ctrl.record_orchestrator(peer_ip, self.headers.get("X-Fleet-Orchestrator", ""), action="stop")
                res = ctrl.stop_ollama()
                self._send_json(200 if res["ok"] else 500, res)
                return

            if path == "/v1/ollama/model":
                if not self._require_orch_enabled():
                    return
                peer_ip = self.client_address[0] if self.client_address else ""
                ctrl.record_orchestrator(peer_ip, self.headers.get("X-Fleet-Orchestrator", ""), action="load")
                ok, msg = ctrl.load_model(str(body.get("model", "")))
                self._send_json(200 if ok else 500, {"ok": ok, "message": msg if ok else "", "error": "" if ok else msg})
                return

            if path == "/v1/ollama/unload":
                if not self._require_orch_enabled():
                    return
                peer_ip = self.client_address[0] if self.client_address else ""
                ctrl.record_orchestrator(peer_ip, self.headers.get("X-Fleet-Orchestrator", ""), action="unload")
                target = str(body.get("model", "")).strip()
                if target:
                    ok, msg = ctrl.unload_model(target)
                    self._send_json(200 if ok else 500, {"ok": ok, "message": f"Unloaded {target}" if ok else "", "error": "" if ok else msg})
                else:
                    _, loaded = ctrl.ollama_models()
                    for m in loaded:
                        ctrl.unload_model(m)
                    self._send_json(200, {"ok": True, "message": f"Unloaded {len(loaded)} model(s)"})
                return

            self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})

    return NodeHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="OpenCode Fleet v2 Worker Node Agent")
    parser.add_argument("--node-id", default=os.environ.get("FLEET_NODE_ID", "local-node"))
    parser.add_argument("--node-name", default=os.environ.get("FLEET_NODE_NAME", "Local Node"))
    parser.add_argument("--bind", default=os.environ.get("FLEET_NODE_BIND", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("FLEET_NODE_PORT", "9100")))
    parser.add_argument("--ollama-url", default=os.environ.get("FLEET_OLLAMA_URL", "http://127.0.0.1:11434"))
    parser.add_argument("--fleet-config", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    fallback_urls = []
    if args.bind not in ("127.0.0.1", "0.0.0.0", "::1"):
        fallback_urls.append(f"http://{args.bind}:11434")
    token = load_node_token()
    ctrl = NodeController(
        node_id=args.node_id,
        node_name=args.node_name,
        ollama_url=args.ollama_url,
        fallback_ollama_urls=fallback_urls,
        fleet_config_path=args.fleet_config,
        token=token,
        dry_run_systemctl=args.dry_run,
    )
    class _FleetHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    servers = [_FleetHTTPServer((args.bind, args.port), make_handler(ctrl))]
    if args.bind not in ("127.0.0.1", "0.0.0.0", "::1"):
        # Also listen on loopback so the local node widget can toggle /v1/control safely
        loopback_srv = _FleetHTTPServer(("127.0.0.1", args.port), make_handler(ctrl))
        servers.append(loopback_srv)
        threading.Thread(target=loopback_srv.serve_forever, daemon=True).start()
        print(f"[fleet-node-agent] {args.node_name} ({args.node_id}) also listening on http://127.0.0.1:{args.port}", flush=True)
    server = servers[0]
    print(f"[fleet-node-agent] {args.node_name} ({args.node_id}) listening on http://{args.bind}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for srv in servers:
            srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
