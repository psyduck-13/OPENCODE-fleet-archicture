"""Shared atomic configuration, state, token, and path helpers for OpenCode Fleet v2."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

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

_LOCK = threading.RLock()


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with fsync + os.replace so concurrent readers never see partial files."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".fleet-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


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
        return token_path.read_text(encoding="utf-8").strip()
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
                base["selected_models"].update({k: str(v) for k, v in saved["selected_models"].items() if v})
            if isinstance(saved.get("selected_efforts"), dict):
                base["selected_efforts"].update({k: str(v) for k, v in saved["selected_efforts"].items() if v})
            if isinstance(saved.get("active_plan_path"), str):
                base["active_plan_path"] = saved["active_plan_path"]
            if isinstance(saved.get("tracked_plans"), list):
                base["tracked_plans"] = [str(p) for p in saved["tracked_plans"] if p]
            if isinstance(saved.get("active_tasks"), dict):
                base["active_tasks"] = {str(k): str(v) for k, v in saved["active_tasks"].items() if v}
            if isinstance(saved.get("next_mode_hint"), str):
                base["next_mode_hint"] = saved["next_mode_hint"]
            base["updated_at"] = saved.get("updated_at", base["updated_at"])
            return base

    def update(self, **changes: Any) -> dict[str, Any]:
        with _LOCK:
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
                data["selected_models"].update({k: str(v) for k, v in changes["selected_models"].items()})
            if "selected_efforts" in changes and isinstance(changes["selected_efforts"], dict):
                data["selected_efforts"].update({k: str(v) for k, v in changes["selected_efforts"].items()})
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
