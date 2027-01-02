"""Shared atomic configuration, state, token, and path helpers for OpenCode Fleet v2."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
FLEET_CONFIG_PATH = CONFIG_DIR / "fleet.json"
FLEET_EXAMPLE_PATH = CONFIG_DIR / "fleet.example.json"
MASTERS_CONFIG_PATH = CONFIG_DIR / "masters.json"
MASTERS_EXAMPLE_PATH = CONFIG_DIR / "masters.example.json"
DEFAULT_STATE_DIR = Path.home() / ".config" / "fleet-v2"
STATE_FILE_NAME = "fleet_state.json"
TOKEN_FILE_NAME = "node.token"
VALID_MASTERS = ("deepseek", "nemotron", "openai")
VALID_MODES = ("plan", "assign", "execute", "analyze", "auto-plan", "auto-execute", "auto-verify")
VALID_DOMAINS = ("coding", "cad", "blender", "pcb")
DEFAULT_DOMAINS = {"coding": True, "cad": False, "blender": False, "pcb": False}
VALID_ONLINE_ENDPOINTS = ("deepseek", "nemotron", "openai", "antigravity")
DEFAULT_ONLINE_ENDPOINTS = {"deepseek": True, "nemotron": True, "openai": True, "antigravity": True}

ALL_EFFORT_LEVELS = ("default", "low", "medium", "high", "xhigh", "max")
_BAKED_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")

# Empirically verified model -> supported effort options per online endpoint.
MODEL_SUPPORTED_EFFORTS: dict[str, dict[str, tuple[str, ...]]] = {
    "nemotron": {
        "nvidia/nemotron-3.5-lightning-30b-a3b": ("default", "high", "max"),
        "nvidia/nemotron-3.5-super-vl-120b-a12b": ("default", "low", "high"),
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning": ("default", "high", "max"),
        "nvidia/nemotron-3.5-bolt-e4b": ("default",),
        "nvidia/nemotron-3-ultra-550b-a55b": ("default",),
        "moonshotai/kimi-k3.1-pro": ("default", "low", "high", "max"),
        "qwen/qwen4-35b-a3b": ("default",),
        "z-ai/glm-5.3-flash": ("default",),
        "minimaxai/minimax-m3.1-flash": ("default",),
    },
    "openai": {
        "gpt-6.2-sol": ALL_EFFORT_LEVELS,
        "gpt-6.2-sol-fast": ALL_EFFORT_LEVELS,
        "gpt-6.3-astra": ALL_EFFORT_LEVELS,
        "gpt-6.3-astra-fast": ALL_EFFORT_LEVELS,
        "gpt-6.2-astra": ALL_EFFORT_LEVELS,
        "gpt-6.1-sol": ALL_EFFORT_LEVELS,
        "gpt-6.1-terra": ALL_EFFORT_LEVELS,
        "gpt-6-sol": ALL_EFFORT_LEVELS,
        "gpt-6-luna": ALL_EFFORT_LEVELS,
        "gpt-5.6-luna": ALL_EFFORT_LEVELS,
    },
    "antigravity": {
        "": ("default", "low", "medium", "high", "xhigh"),
        "default": ("default", "low", "medium", "high", "xhigh"),
        "default (agy)": ("default", "low", "medium", "high", "xhigh"),
    },
}


def supported_efforts_for_model(endpoint_id: str, model_name: str) -> list[str]:
    """Return the exact ordered list of valid effort options for (endpoint_id, model_name)."""
    ep = str(endpoint_id or "").strip().lower()
    if ep in ("nvidia", "nemotron"):
        ep = "nemotron"
    elif ep in ("codex", "openai"):
        ep = "openai"
    elif ep in ("agy", "agy-cli", "antigravity"):
        ep = "antigravity"
    m = str(model_name or "").strip()
    m_low = m.lower()

    if ep == "antigravity":
        if not m_low or m_low in ("default", "default (agy)"):
            return ["default", "low", "medium", "high", "xhigh"]
        # Models with a baked-in effort suffix (e.g. gemini-4-neon-high) reject any other --effort
        for lvl in _BAKED_EFFORT_SUFFIXES:
            if m_low.endswith(f"-{lvl}"):
                return ["default"]
        return ["default", "low", "medium", "high", "xhigh"]

    ep_map = MODEL_SUPPORTED_EFFORTS.get(ep)
    if ep_map:
        if m in ep_map:
            return list(ep_map[m])
        # Case-insensitive or provider-stripped lookup (e.g. "nvidia/qwen/qwen4-35b-a3b")
        m_stripped = m_low
        if m_stripped.startswith(f"{ep}/"):
            m_stripped = m_stripped[len(ep) + 1:]
        if ep == "nemotron" and m_stripped.startswith("nvidia/") and m_stripped.count("/") >= 2:
            m_stripped = m_stripped[len("nvidia/"):]
        for k, vals in ep_map.items():
            if k.lower() == m_low or k.lower() == m_stripped:
                return list(vals)
    if ep == "openai":
        return list(ALL_EFFORT_LEVELS)
    return list(ALL_EFFORT_LEVELS)


def sanitize_effort_for_model(endpoint_id: str, model_name: str, effort: str) -> str:
    """Return a valid non-default effort for (endpoint_id, model_name), or '' (default) if unsupported."""
    eff = str(effort or "").strip().lower()
    if not eff or eff == "default":
        return ""
    valid = supported_efforts_for_model(endpoint_id, model_name)
    if eff in valid:
        return eff
    # For Antigravity default model, clamp 'max' -> 'xhigh' instead of failing with INVALID
    ep = str(endpoint_id or "").strip().lower()
    if ep in ("agy", "agy-cli", "antigravity") and eff == "max" and "xhigh" in valid:
        return "xhigh"
    return ""

_LOCK = threading.RLock()


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Cross-process advisory lock using a sibling `.lock` file (`fcntl.flock`)."""
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write_text(path: Path, text: str, *, preserve_mode: bool = False, dir_mode: int | None = None) -> None:
    """Atomically write UTF-8 text with flush + fsync + parent-dir fsync."""
    path = Path(path)
    if dir_mode is not None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=dir_mode)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    orig_mode: int | None = None
    if preserve_mode and path.is_file() and not path.is_symlink():
        try:
            orig_mode = path.stat().st_mode & 0o777
        except OSError:
            orig_mode = None
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".fleet-", suffix=".tmp")
    tmp = Path(tmp_name)
    fh = None
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        fh = None
        if orig_mode is not None:
            os.chmod(tmp, orig_mode)
        os.replace(tmp, path)
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        tmp.unlink(missing_ok=True)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with fsync + os.replace so concurrent readers never see partial files."""
    atomic_write_text(path, json.dumps(data, indent=2) + "\n", dir_mode=0o700 if Path(path).parent == DEFAULT_STATE_DIR else None)


def load_json_safe(path: Path, fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file():
        return dict(fallback or {})
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(fallback or {})
    except Exception:
        return dict(fallback or {})


def resolve_fleet_config_path(custom: Path | None = None) -> Path:
    if custom and Path(custom).is_file():
        return Path(custom)
    if FLEET_CONFIG_PATH.is_file():
        return FLEET_CONFIG_PATH
    return FLEET_EXAMPLE_PATH


def resolve_masters_config_path(custom: Path | None = None) -> Path:
    if custom and Path(custom).is_file():
        return Path(custom)
    if MASTERS_CONFIG_PATH.is_file():
        return MASTERS_CONFIG_PATH
    return MASTERS_EXAMPLE_PATH


def load_fleet_config(custom: Path | None = None) -> dict[str, Any]:
    return load_json_safe(resolve_fleet_config_path(custom), {"version": 2, "nodes": []})


def load_masters_config(custom: Path | None = None) -> dict[str, Any]:
    return load_json_safe(resolve_masters_config_path(custom), {"default_master": "deepseek", "masters": {}})


def load_node_token(state_dir: Path = DEFAULT_STATE_DIR) -> str:
    env_tok = os.environ.get("FLEET_NODE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_path = Path(state_dir) / TOKEN_FILE_NAME
    if token_path.is_file():
        try:
            return token_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


class FleetStateStore:
    """Thread-safe shared state store connecting Orchestrator Widget <-> OpenCode MCP.

    Stores:
      - active_master: "deepseek" | "nemotron" | "openai"
      - active_mode: "plan" | "execute" | "analyze"
      - enabled_nodes: {node_id: bool}  (user's Usage toggle in Orchestrator Widget)
      - selected_models: {node_id: model_name}
      - active_plan_path: optional path to active .fleet/plan.json
      - updated_at: epoch seconds
    """

    def __init__(self, state_path: Path | None = None, fleet_config_path: Path | None = None):
        self.state_path = Path(state_path) if state_path else (DEFAULT_STATE_DIR / STATE_FILE_NAME)
        self.fleet_config_path = fleet_config_path

    def _defaults(self) -> dict[str, Any]:
        cfg = load_fleet_config(self.fleet_config_path)
        enabled = {n["id"]: bool(n.get("enabled", False)) for n in cfg.get("nodes", []) if n.get("id")}
        return {
            "version": 2,
            "active_master": cfg.get("active_master", "deepseek")
            if cfg.get("active_master") in VALID_MASTERS
            else "deepseek",
            "active_mode": "plan",
            "enabled_nodes": enabled,
            "enabled_domains": dict(DEFAULT_DOMAINS),
            "enabled_online_endpoints": dict(DEFAULT_ONLINE_ENDPOINTS),
            "selected_models": {},
            "selected_efforts": {},
            "active_plan_path": "",
            "tracked_plans": [],
            "active_tasks": {},
            "next_mode_hint": "",
            "auto_replan_enabled": True,
            "infra_diag_threshold": 2,
            "same_error_diag_threshold": 5,
            "max_auto_replan_depth": 2,
            "replan_endpoint": "auto",
            "replan_model": "",
            "updated_at": time.time(),
        }

    def read(self) -> dict[str, Any]:
        with _LOCK:
            base = self._defaults()
            saved = load_json_safe(self.state_path)
            if not saved:
                return base
            if saved.get("active_master") in VALID_MASTERS:
                base["active_master"] = saved["active_master"]
            if saved.get("active_mode") in VALID_MODES:
                base["active_mode"] = saved["active_mode"]
            if isinstance(saved.get("enabled_nodes"), dict):
                base["enabled_nodes"].update({k: bool(v) for k, v in saved["enabled_nodes"].items()})
            if isinstance(saved.get("enabled_domains"), dict):
                for k, v in saved["enabled_domains"].items():
                    if k in VALID_DOMAINS:
                        base["enabled_domains"][k] = bool(v)
            if isinstance(saved.get("enabled_online_endpoints"), dict):
                for k, v in saved["enabled_online_endpoints"].items():
                    if k in VALID_ONLINE_ENDPOINTS:
                        base["enabled_online_endpoints"][k] = bool(v)
            if isinstance(saved.get("selected_models"), dict):
                base["selected_models"].update({str(k).strip(): str(v).strip() for k, v in saved["selected_models"].items() if str(k).strip() and str(v).strip()})
            if isinstance(saved.get("selected_efforts"), dict):
                base["selected_efforts"].update({str(k).strip(): str(v).strip() for k, v in saved["selected_efforts"].items() if str(k).strip() and str(v).strip()})
            if isinstance(saved.get("active_plan_path"), str):
                base["active_plan_path"] = saved["active_plan_path"]
            if isinstance(saved.get("tracked_plans"), list):
                base["tracked_plans"] = [str(p) for p in saved["tracked_plans"] if p]
            if isinstance(saved.get("active_tasks"), dict):
                base["active_tasks"] = {str(k): str(v) for k, v in saved["active_tasks"].items() if v}
            if isinstance(saved.get("next_mode_hint"), str):
                base["next_mode_hint"] = saved["next_mode_hint"]
            if "auto_replan_enabled" in saved:
                base["auto_replan_enabled"] = bool(saved["auto_replan_enabled"])
            if saved.get("infra_diag_threshold") is not None:
                try:
                    base["infra_diag_threshold"] = max(1, min(10, int(saved["infra_diag_threshold"])))
                except (TypeError, ValueError):
                    pass
            if saved.get("same_error_diag_threshold") is not None:
                try:
                    base["same_error_diag_threshold"] = max(2, min(20, int(saved["same_error_diag_threshold"])))
                except (TypeError, ValueError):
                    pass
            if saved.get("max_auto_replan_depth") is not None:
                try:
                    base["max_auto_replan_depth"] = max(0, min(5, int(saved["max_auto_replan_depth"])))
                except (TypeError, ValueError):
                    pass
            if isinstance(saved.get("replan_endpoint"), str) and saved["replan_endpoint"].strip():
                base["replan_endpoint"] = saved["replan_endpoint"].strip()
            if isinstance(saved.get("replan_model"), str):
                base["replan_model"] = saved["replan_model"].strip()
            # Preserve unknown forward-compatible keys instead of silently dropping them on save
            for k, v in saved.items():
                if k not in base:
                    base[k] = v
            base["updated_at"] = saved.get("updated_at", base["updated_at"])
            return base

    def update(self, **changes: Any) -> dict[str, Any]:
        with _LOCK, file_lock(self.state_path):
            data = self.read()
            if "active_master" in changes:
                m = str(changes["active_master"]).lower()
                if m not in VALID_MASTERS:
                    raise ValueError(f"Invalid master '{m}'. Choose one of: {', '.join(VALID_MASTERS)}")
                data["active_master"] = m
            if "active_mode" in changes:
                mode = str(changes["active_mode"]).lower()
                if mode not in VALID_MODES:
                    raise ValueError(f"Invalid mode '{mode}'. Choose one of: {', '.join(VALID_MODES)}")
                data["active_mode"] = mode
            if "enabled_nodes" in changes and isinstance(changes["enabled_nodes"], dict):
                data["enabled_nodes"].update({k: bool(v) for k, v in changes["enabled_nodes"].items()})
            if "enabled_domains" in changes and isinstance(changes["enabled_domains"], dict):
                for k, v in changes["enabled_domains"].items():
                    if k in VALID_DOMAINS:
                        data["enabled_domains"][k] = bool(v)
            if "enabled_online_endpoints" in changes and isinstance(changes["enabled_online_endpoints"], dict):
                for k, v in changes["enabled_online_endpoints"].items():
                    if k in VALID_ONLINE_ENDPOINTS:
                        data["enabled_online_endpoints"][k] = bool(v)
            if "selected_models" in changes and isinstance(changes["selected_models"], dict):
                cur_m = dict(data.get("selected_models") or {})
                for k, v in changes["selected_models"].items():
                    ks = str(k).strip()
                    vs = str(v).strip()
                    if not ks:
                        continue
                    if vs:
                        cur_m[ks] = vs
                    else:
                        cur_m.pop(ks, None)
                data["selected_models"] = cur_m
            if "selected_efforts" in changes and isinstance(changes["selected_efforts"], dict):
                cur_e = dict(data.get("selected_efforts") or {})
                for k, v in changes["selected_efforts"].items():
                    ks = str(k).strip()
                    vs = str(v).strip()
                    if not ks:
                        continue
                    if vs:
                        cur_e[ks] = vs
                    else:
                        cur_e.pop(ks, None)
                data["selected_efforts"] = cur_e
            if "active_plan_path" in changes:
                ap = str(changes["active_plan_path"] or "")
                data["active_plan_path"] = ap
                if ap:
                    tp = list(data.get("tracked_plans") or [])
                    if ap not in tp:
                        tp.insert(0, ap)
                    data["tracked_plans"] = tp[:12]
            if "tracked_plans" in changes and isinstance(changes["tracked_plans"], list):
                data["tracked_plans"] = [str(p) for p in changes["tracked_plans"] if p][:12]
            if "active_tasks" in changes and isinstance(changes["active_tasks"], dict):
                cur = dict(data.get("active_tasks") or {})
                for k, v in changes["active_tasks"].items():
                    if v:
                        cur[str(k)] = str(v)
                    else:
                        cur.pop(str(k), None)
                data["active_tasks"] = cur
            if "next_mode_hint" in changes:
                data["next_mode_hint"] = str(changes["next_mode_hint"] or "").lower()
            if "auto_replan_enabled" in changes:
                data["auto_replan_enabled"] = bool(changes["auto_replan_enabled"])
            if "infra_diag_threshold" in changes:
                data["infra_diag_threshold"] = max(1, min(10, int(changes["infra_diag_threshold"])))
            if "same_error_diag_threshold" in changes:
                data["same_error_diag_threshold"] = max(2, min(20, int(changes["same_error_diag_threshold"])))
            if "max_auto_replan_depth" in changes:
                data["max_auto_replan_depth"] = max(0, min(5, int(changes["max_auto_replan_depth"])))
            if "replan_endpoint" in changes:
                data["replan_endpoint"] = str(changes["replan_endpoint"] or "auto").strip() or "auto"
            if "replan_model" in changes:
                data["replan_model"] = str(changes["replan_model"] or "").strip()
            data["updated_at"] = time.time()
            atomic_write_json(self.state_path, data)
            return data

    def set_master(self, master: str) -> dict[str, Any]:
        return self.update(active_master=master)

    def set_mode(self, mode: str) -> dict[str, Any]:
        return self.update(active_mode=mode)

    def set_node_enabled(self, node_id: str, enabled: bool) -> dict[str, Any]:
        return self.update(enabled_nodes={node_id: bool(enabled)})

    def set_domain(self, domain: str, enabled: bool) -> dict[str, Any]:
        d = str(domain).lower()
        if d not in VALID_DOMAINS:
            raise ValueError(f"Invalid domain '{d}'. Choose one of: {', '.join(VALID_DOMAINS)}")
        return self.update(enabled_domains={d: bool(enabled)})

    def set_node_model(self, node_id: str, model: str) -> dict[str, Any]:
        return self.update(selected_models={node_id: model})

    def set_endpoint_effort(self, endpoint_id: str, effort: str) -> dict[str, Any]:
        return self.update(selected_efforts={str(endpoint_id): str(effort)})

    def set_online_endpoint_enabled(self, endpoint_id: str, enabled: bool) -> dict[str, Any]:
        key = str(endpoint_id).lower()
        if key not in VALID_ONLINE_ENDPOINTS:
            raise ValueError(f"Invalid online endpoint '{key}'.")
        return self.update(enabled_online_endpoints={key: bool(enabled)})
