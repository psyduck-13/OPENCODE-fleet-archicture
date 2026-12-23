"""ZeroTier VPN local LLM fleet discovery, live health probing, capability scoring,
and content-free telemetry emission (feeds the llm-status floating widget)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "opencode.json"
DEFAULT_PROFILE = PROJECT_ROOT / "capability-profile-v4.json"
LIVE_JOURNAL = PROJECT_ROOT / "orchestrator-v4-runs" / "live-fleet" / "events.jsonl"
ROUTING_CONFIG = PROJECT_ROOT / ".control-center" / "fleet-routing.json"
DEFAULT_SLOTS = ("asus", "i7", "i9", "gpu2")


def load_enabled_slots(routing_path: Path = ROUTING_CONFIG) -> dict[str, bool]:
    """Read per-slot enable/disable checkboxes persisted by the llm-status widget."""
    enabled = {slot: True for slot in DEFAULT_SLOTS}
    try:
        path = Path(routing_path)
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            saved = data.get("enabled_slots") or {}
            for slot in DEFAULT_SLOTS:
                if slot in saved:
                    enabled[slot] = bool(saved[slot])
    except Exception:
        pass
    return enabled


def save_enabled_slots(enabled: dict[str, bool], routing_path: Path = ROUTING_CONFIG) -> None:
    """Atomically persist per-slot enable/disable checkboxes."""
    path = Path(routing_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "enabled_slots": {slot: bool(enabled.get(slot, True)) for slot in DEFAULT_SLOTS},
        "updated_epoch": time.time(),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)

# Canonical 4-laptop ZeroTier VPN worker catalog:
# worker_key -> (opencode_provider, model_id, physical_slot, role_tags, default_tok_s)
REGISTERED_WORKERS: dict[str, tuple[str, str, str, tuple[str, ...], float]] = {
    "i7": ("lenovo-i7-colibri", "qwen36-35b", "i7", ("implementation", "algorithm", "refactor", "integration", "debug"), 32.0),
    "gpu2": ("lenovo-gpu-2-colibri", "qwen36-35b", "gpu2", ("implementation", "algorithm", "refactor", "integration", "debug"), 32.0),
    "gpt-oss": ("ollama", "gpt-oss:20b", "asus", ("debug", "quick_edit", "implementation", "refactor"), 43.0),
    "gemma": ("ollama", "gemma4:12b", "asus", ("explore", "docs", "test", "scout", "quick_edit"), 40.0),
    "devstral": ("ollama", "devstral-small-2:24b", "asus", ("specialist", "implementation", "algorithm", "refactor"), 28.0),
    "i9": ("lenovo-i9-colibri", "qwen36-35b", "i9", ("test", "docs", "review", "background", "implementation"), 11.5),
}

TASK_TYPE_CAPABILITY = {
    "implementation": "implementation",
    "code": "implementation",
    "feature": "implementation",
    "algorithm": "algorithms",
    "debug": "debugging",
    "fix": "debugging",
    "refactor": "implementation",
    "test": "test_engineering",
    "docs": "implementation",
    "explore": "implementation",
    "scout": "implementation",
    "integration": "integration",
    "specialist": "algorithms",
    "quick_edit": "debugging",
}

SLOT_DISPLAY = {
    "asus": "ASUS TUF A14 (Ollama)",
    "i7": "Lenovo i7 (Colibri Vulkan · ZeroTier)",
    "gpu2": "Lenovo GPU 2 (Colibri Vulkan · ZeroTier)",
    "i9": "Lenovo i9 (Colibri CPU · ZeroTier)",
}

_JOURNAL_LOCK = threading.Lock()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Prevent credential leakage on unexpected HTTP redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def emit_fleet_event(kind: str, **data: Any) -> None:
    """Append a content-free telemetry event so llm-status activity bars light up live."""
    try:
        LIVE_JOURNAL.parent.mkdir(parents=True, exist_ok=True)
        event = {
            "version": 1,
            "ts": time.time(),
            "mono_ns": time.monotonic_ns(),
            "policy": "local-fleet-mcp",
            "type": kind,
            **data,
        }
        line = json.dumps(event, separators=(",", ":")) + "\n"
        with _JOURNAL_LOCK:
            with LIVE_JOURNAL.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


@dataclass
class LocalWorker:
    key: str
    provider: str
    model: str
    slot: str
    base_url: str  # ends with /v1
    roles: tuple[str, ...]
    est_tok_s: float
    api_key: str = field(default="", repr=False)
    context_limit: int = 16384
    output_limit: int = 4096

    @property
    def host_port(self) -> str:
        return urlsplit(self.base_url).netloc

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model}"


def _resolve_api_key(provider_cfg: dict, root: Path, slot: str) -> str:
    raw = provider_cfg.get("settings", {}).get("apiKey", "")
    if isinstance(raw, str) and raw.startswith("{file:") and raw.endswith("}"):
        p = Path(raw[6:-1]).expanduser()
        if not p.is_absolute():
            p = root / p
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
        return ""
    if isinstance(raw, str) and raw.startswith("{env:") and raw.endswith("}"):
        return os.environ.get(raw[5:-1], "").strip()
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if slot == "asus":
        return "ollama"
    return os.environ.get(f"COLIBRI_{slot.upper()}_API_KEY", "").strip()


def load_workers(config_path: Path = DEFAULT_CONFIG) -> dict[str, LocalWorker]:
    """Load configured local workers from opencode.json."""
    config_path = Path(config_path)
    if not config_path.is_file():
        return {}
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    providers = cfg.get("providers", {})
    workers: dict[str, LocalWorker] = {}

    for key, (provider_name, model_id, slot, roles, est_tok_s) in REGISTERED_WORKERS.items():
        pcfg = providers.get(provider_name)
        if not pcfg:
            continue
        models = pcfg.get("models", {})
        if model_id not in models:
            continue
        settings = pcfg.get("settings", {})
        base_url = settings.get("baseURL") or ("http://127.0.0.1:11434/v1" if slot == "asus" else "")
        if not base_url:
            continue
        base_url = base_url.rstrip("/")
        if not base_url.endswith("/v1"):
            base_url += "/v1"
        api_key = _resolve_api_key(pcfg, config_path.parent, slot)
        limits = models[model_id].get("limit", {})
        workers[key] = LocalWorker(
            key=key,
            provider=provider_name,
            model=model_id,
            slot=slot,
            base_url=base_url,
            roles=roles,
            est_tok_s=est_tok_s,
            api_key=api_key,
            context_limit=int(limits.get("context", 16384)),
            output_limit=int(limits.get("output", 4096)),
        )
    return workers


def load_capability_stats(profile_path: Path = DEFAULT_PROFILE) -> dict[str, dict[str, float]]:
    """Aggregate historical pass-rate & latency stats from capability-profile-v4.json."""
    totals: dict[str, dict[str, float]] = {}
    if not profile_path.is_file():
        return totals
    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        sources = [profile.get("stats", {})] + list((profile.get("observations") or {}).values())
        for src in sources:
            if not isinstance(src, dict):
                continue
            for k, v in src.items():
                entry = totals.setdefault(k, {"n": 0.0, "passed": 0.0, "seconds": 0.0})
                entry["n"] += float(v.get("n", 0))
                entry["passed"] += float(v.get("passed", 0))
                entry["seconds"] += float(v.get("seconds", 0.0))
    except Exception:
        pass
    return totals


def score_worker_for_task(
    worker: LocalWorker,
    task_type: str,
    stats: dict[str, dict[str, float]],
    busy_slots: set[str],
) -> float:
    """Lower score = better choice for this task_type."""
    cap = TASK_TYPE_CAPABILITY.get(task_type, "implementation")
    rec = stats.get(f"{worker.key}/{cap}")
    if rec and rec["n"] > 0:
        reliability = (rec["passed"] + 1.0) / (rec["n"] + 2.0)
        mean_s = rec["seconds"] / rec["n"]
    else:
        reliability = 0.70
        mean_s = 120.0 / max(1.0, worker.est_tok_s / 15.0)

    # Role affinity bonus
    role_bonus = 0.72 if task_type in worker.roles else 1.0
    # Prefer idle physical slots strongly over busy ones
    busy_penalty = 2.5 if worker.slot in busy_slots else 1.0
    # Slight speed tie-breaker (prefer faster GPU/Vulkan laptops over CPU i9 for interactive work)
    speed_factor = 1.0 + (20.0 / max(5.0, worker.est_tok_s)) * 0.25
    return (mean_s / (reliability ** 2)) * role_bonus * busy_penalty * speed_factor


def probe_slot(slot: str, slot_workers: list[LocalWorker], timeout: float = 2.5) -> dict[str, Any]:
    """Probe one physical laptop over loopback or ZeroTier VPN."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    rep = slot_workers[0]
    root_url = rep.base_url.removesuffix("/v1")
    info: dict[str, Any] = {
        "slot": slot,
        "name": SLOT_DISPLAY.get(slot, slot),
        "endpoint": rep.host_port,
        "online": False,
        "ready": False,
        "models_available": [],
        "resident_models": [],
        "active_requests": 0,
        "queued_requests": 0,
        "workers": [w.key for w in slot_workers],
        "error": None,
    }
    started = time.monotonic()
    try:
        if slot == "asus":
            with opener.open(urllib.request.Request(root_url + "/api/tags"), timeout=timeout) as r:
                tags = json.load(r).get("models", [])
            with opener.open(urllib.request.Request(root_url + "/api/ps"), timeout=timeout) as r:
                ps = json.load(r).get("models", [])
            installed = [m.get("name", "") for m in tags]
            resident = [m.get("name", "") for m in ps]
            info["online"] = True
            info["models_available"] = [w.model for w in slot_workers if w.model in installed]
            info["resident_models"] = resident
            info["ready"] = bool(info["models_available"])
            info["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
        else:
            headers = {"Authorization": f"Bearer {rep.api_key}"} if rep.api_key else {}
            with opener.open(urllib.request.Request(root_url + "/health", headers=headers), timeout=timeout) as r:
                health = json.load(r)
            with opener.open(urllib.request.Request(rep.base_url + "/models", headers=headers), timeout=timeout) as r:
                models = [m.get("id", "") for m in json.load(r).get("data", [])]
            sched = health.get("scheduler", {})
            info["online"] = True
            info["models_available"] = models
            info["resident_models"] = models
            info["ready"] = (rep.model in models) and (health.get("status") in ("ok", "ready", "healthy"))
            info["active_requests"] = int(sched.get("active", 0) or 0)
            info["queued_requests"] = int(sched.get("queued", 0) or 0)
            info["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
    except urllib.error.HTTPError as exc:
        info["error"] = f"HTTP {exc.code}"
    except Exception as exc:
        info["error"] = type(exc).__name__
    return info


def probe_fleet(workers: dict[str, LocalWorker], timeout: float = 2.5) -> dict[str, dict[str, Any]]:
    """Probe all physical slots concurrently."""
    by_slot: dict[str, list[LocalWorker]] = {}
    for w in workers.values():
        by_slot.setdefault(w.slot, []).append(w)
    if not by_slot:
        return {}
    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, len(by_slot))) as pool:
        futs = {slot: pool.submit(probe_slot, slot, ws, timeout) for slot, ws in by_slot.items()}
        for slot, fut in futs.items():
            results[slot] = fut.result()
    return results
