"""Application MCP lifecycle & socket-health helper for OpenCode Fleet v2.

Manages local GUI design applications running on the ASUS orchestrator:
  - coding  : always available (workspace files + fleet-v2 batch queue)
  - cad     : FreeCAD (/usr/local/bin/freecad) + freecad-mcp (RPC 127.0.0.1:9875)
  - blender : Blender (/usr/local/bin/blender) + mcp-for-blender (TCP 127.0.0.1:9876)
  - pcb     : KiCad (/usr/bin/kicad) + KiCAD-MCP-Server (dist/index.js)
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any

DEFAULT_APP_MCP_ROOT = Path("/home/dum-e/LLM-Benchmark/ApplicationMCP")
_LAUNCH_GRACE_S = 20.0
_LAST_LAUNCH: dict[str, float] = {}


def _find_app_mcp_root() -> Path:
    env = os.environ.get("APPLICATION_MCP_DIR", "").strip()
    if env and Path(env).is_dir():
        return Path(env)
    if DEFAULT_APP_MCP_ROOT.is_dir():
        return DEFAULT_APP_MCP_ROOT
    sibling = Path(__file__).resolve().parent.parent.parent / "ApplicationMCP"
    return sibling


def domain_specs(app_mcp_root: Path | None = None) -> dict[str, dict[str, Any]]:
    root = app_mcp_root or _find_app_mcp_root()
    blender_bin = shutil.which("blender") or "/usr/local/bin/blender"
    freecad_bin = shutil.which("freecad") or "/usr/local/bin/freecad"
    kicad_bin = shutil.which("kicad") or "/usr/bin/kicad"
    blender_mcp = str(Path.home() / ".local" / "bin" / "mcp-for-blender")
    freecad_mcp = str(root / "freecad-mcp" / ".venv" / "bin" / "freecad-mcp")
    kicad_entry = str(root / "KiCAD-MCP-Server" / "dist" / "index.js")
    node_bin = shutil.which("node") or "/usr/bin/node"

    return {
        "coding": {
            "id": "coding",
            "label": "Coding",
            "mcp_name": "fleet-v2",
            "app_name": "Workspace",
            "binary": "",
            "proc_match": "",
            "port": None,
            "mcp_cmd": [],
            "hint": "Source code generation & tests across ZeroTier worker nodes",
        },
        "cad": {
            "id": "cad",
            "label": "CAD",
            "mcp_name": "freecad",
            "app_name": "FreeCAD",
            "binary": freecad_bin,
            "proc_match": "freecad",
            "port": 9875,
            "mcp_cmd": [freecad_mcp],
            "hint": "Start FreeCAD -> MCP Addon workbench -> Start RPC Server (127.0.0.1:9875)",
        },
        "blender": {
            "id": "blender",
            "label": "Blender",
            "mcp_name": "blender",
            "app_name": "Blender",
            "binary": blender_bin,
            "proc_match": "blender",
            "port": 9876,
            "mcp_cmd": [blender_mcp],
            "hint": "In Blender 3D Viewport press N -> MCP for Blender -> Connect (127.0.0.1:9876)",
        },
        "pcb": {
            "id": "pcb",
            "label": "PCB",
            "mcp_name": "kicad",
            "app_name": "KiCad",
            "binary": kicad_bin,
            "proc_match": "kicad",
            "port": None,
            "mcp_cmd": [node_bin, kicad_entry],
            "hint": "KiCad MCP Server (dist/index.js) + kicad-cli ERC/DRC",
        },
    }


def _tcp_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _proc_running(match: str) -> bool:
    if not match:
        return True
    try:
        r = subprocess.run(
            ["pgrep", "-f", match],
            capture_output=True,
            text=True,
            timeout=1.0,
        )
        if r.returncode != 0:
            return False
        # Ignore matching MCP helper python processes when checking the GUI binary itself
        my_pid = str(os.getpid())
        for line in r.stdout.splitlines():
            pid = line.strip()
            if not pid or pid == my_pid:
                continue
            try:
                raw_argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
                argv_parts = [p.decode("utf-8", "replace") for p in raw_argv if p]
                if not argv_parts:
                    continue
                exe_name = Path(argv_parts[0]).name.lower()
                full_cmd = " ".join(argv_parts).lower()
            except Exception:
                continue
            if "app_launcher" in full_cmd:
                continue
            # Ignore MCP helper scripts (python/node running an MCP server), but don't
            # false-positive on workspace paths containing the substring "mcp".
            if exe_name.startswith("python") or exe_name in ("node", "nodejs"):
                if any("mcp" in Path(a).name.lower() for a in argv_parts[1:] if a):
                    continue
            if match.lower() in exe_name or (exe_name.startswith("appimage") and match.lower() in Path(argv_parts[1]).name.lower() if len(argv_parts) > 1 else False):
                return True
        return False
    except Exception:
        return False


def _mcp_installed(spec: dict[str, Any]) -> bool:
    cmd = spec.get("mcp_cmd") or []
    if not cmd:
        return True
    # Last argument for node <entry.js> or sole binary for Python MCP
    target = cmd[-1]
    return Path(target).is_file() or bool(shutil.which(target))


def probe_domain(domain_id: str, enabled: bool, app_mcp_root: Path | None = None) -> dict[str, Any]:
    specs = domain_specs(app_mcp_root)
    spec = specs.get(domain_id)
    if not spec:
        return {"id": domain_id, "label": domain_id.title(), "enabled": enabled, "status": "missing", "detail": "Unknown domain"}

    if domain_id == "coding":
        return {
            "id": "coding",
            "label": "Coding",
            "mcp_name": "fleet-v2",
            "enabled": enabled,
            "app_running": True,
            "socket_open": True,
            "mcp_installed": True,
            "status": "ready" if enabled else "stopped",
            "detail": "Ready (Fleet v2 batch queue)" if enabled else "Disabled",
        }

    bin_ok = bool(spec["binary"]) and (Path(spec["binary"]).is_file() or bool(shutil.which(spec["binary"])))
    mcp_ok = _mcp_installed(spec)
    running = _proc_running(spec["proc_match"])
    port = spec.get("port")
    sock_open = _tcp_open(port) if port else running
    launching = (time.monotonic() - _LAST_LAUNCH.get(domain_id, 0.0)) < _LAUNCH_GRACE_S

    if not bin_ok or not mcp_ok:
        status = "missing"
        missing_parts = []
        if not bin_ok:
            missing_parts.append(f"{spec['app_name']} binary")
        if not mcp_ok:
            missing_parts.append(f"{spec['mcp_name']} MCP")
        detail = f"Missing: {', '.join(missing_parts)}"
    elif not enabled:
        status = "stopped"
        detail = f"{spec['app_name']} running (domain disabled)" if running else "Disabled"
    elif sock_open:
        status = "ready"
        detail = f"{spec['app_name']} ready (127.0.0.1:{port})" if port else f"{spec['app_name']} running"
    elif running:
        status = "starting" if launching else "no_socket"
        detail = f"Waiting for {spec['app_name']} socket :{port}..." if launching else spec["hint"]
    elif launching:
        status = "starting"
        detail = f"Launching {spec['app_name']}..."
    else:
        status = "stopped"
        detail = f"{spec['app_name']} closed — toggle ON to launch"

    return {
        "id": domain_id,
        "label": spec["label"],
        "mcp_name": spec["mcp_name"],
        "app_name": spec["app_name"],
        "port": port,
        "enabled": enabled,
        "app_running": running,
        "socket_open": sock_open,
        "mcp_installed": mcp_ok,
        "binary_installed": bin_ok,
        "status": status,
        "detail": detail,
    }


def probe_all_domains(enabled_domains: dict[str, bool], app_mcp_root: Path | None = None) -> list[dict[str, Any]]:
    order = ("coding", "cad", "blender", "pcb")
    return [probe_domain(d, bool(enabled_domains.get(d, d == "coding")), app_mcp_root) for d in order]


def ensure_domain_app(domain_id: str, app_mcp_root: Path | None = None) -> dict[str, Any]:
    """Launch the local GUI application detached if it is closed. Never blocks waiting for GUI."""
    if domain_id == "coding":
        return {"ok": True, "domain": "coding", "action": "none", "status": "ready"}
    specs = domain_specs(app_mcp_root)
    spec = specs.get(domain_id)
    if not spec:
        return {"ok": False, "domain": domain_id, "error": f"Unknown domain: {domain_id}"}

    binary = spec["binary"]
    if not (Path(binary).is_file() or shutil.which(binary)):
        return {"ok": False, "domain": domain_id, "error": f"{spec['app_name']} binary not found at {binary}"}

    if _proc_running(spec["proc_match"]):
        port = spec.get("port")
        sock = _tcp_open(port) if port else True
        return {
            "ok": True,
            "domain": domain_id,
            "action": "already_running",
            "socket_open": sock,
            "status": "ready" if sock else "no_socket",
            "detail": spec["hint"] if (port and not sock) else f"{spec['app_name']} is already running",
        }

    try:
        env = dict(os.environ)
        subprocess.Popen(
            [binary],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        _LAST_LAUNCH[domain_id] = time.monotonic()
        return {
            "ok": True,
            "domain": domain_id,
            "action": "launched",
            "status": "starting",
            "detail": f"Launched {spec['app_name']} — {spec['hint']}",
        }
    except Exception as exc:
        return {"ok": False, "domain": domain_id, "error": str(exc)}


def build_app_mcp_servers(app_mcp_root: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return OpenCode mcp.servers entries for installed local ApplicationMCP servers."""
    servers: dict[str, dict[str, Any]] = {}
    specs = domain_specs(app_mcp_root)
    for did in ("blender", "cad", "pcb"):
        spec = specs[did]
        if _mcp_installed(spec):
            servers[spec["mcp_name"]] = {
                "type": "local",
                "command": list(spec["mcp_cmd"]),
            }
    return servers
