#!/usr/bin/env python3
"""Zero-dependency terminal CLI (`fleet-node`) for headless/server Ollama worker nodes.

Works on any Linux server OS with NO GUI, NO PySide6, and NO display session.
Talks directly to the local loopback node agent (`http://127.0.0.1:9100`).

Commands:
  fleet-node status [--json]            Show node health, orchestration lock, models & metrics
  fleet-node enable                     Enable orchestrator control (remote tasks allowed)
  fleet-node disable                    Disable orchestrator control (local-only; HTTP 403 remote)
  fleet-node start [--model NAME]       Start Ollama service (optionally load a model)
  fleet-node stop                       Unload models and stop Ollama service
  fleet-node restart [--model NAME]     Restart Ollama service (optionally load a model)
  fleet-node models                     List installed models and mark currently loaded one
  fleet-node model <NAME>               Load/switch active model (alias: `load <NAME>`)
  fleet-node unload [NAME]              Unload specified model (or all loaded models)
  fleet-node probe                      Check health & RTT of node agent and Ollama API
  fleet-node agent <start|stop|restart|status|logs>   Manage fleet-node-agent.service
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def _agent_base() -> str:
    url = os.environ.get("FLEET_AGENT_URL", "").strip()
    if url:
        return url.rstrip("/")
    port = os.environ.get("FLEET_NODE_PORT", "9100").strip() or "9100"
    return f"http://127.0.0.1:{port}"


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _load_token_for_remote(base: str) -> str:
    try:
        host = (urllib.parse.urlparse(base).hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return ""
    except Exception:
        return ""
    tok = os.environ.get("FLEET_NODE_TOKEN", "").strip()
    if tok:
        return tok
    tok_path = Path.home() / ".config" / "fleet-v2" / "node.token"
    try:
        if tok_path.is_file():
            return tok_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _http_json(
    base: str,
    path: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> tuple[int, dict[str, Any]]:
    data = None
    headers = {"Accept": "application/json", "X-Fleet-Control": "1"}
    tok = _load_token_for_remote(base)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"ok": False, "error": raw.strip() or f"HTTP {exc.code}"}
        return exc.code, body
    except Exception as exc:
        return 0, {"ok": False, "error": f"Cannot reach node agent at {base}: {exc}"}


def _detect_agent_unit_scope() -> list[str]:
    """Return `['systemctl']` for system-level server service, or `['systemctl', '--user']`."""
    if Path("/etc/systemd/system/fleet-node-agent.service").is_file():
        return ["systemctl"]
    return ["systemctl", "--user"]


def _format_status(data: dict[str, Any]) -> str:
    ollama = data.get("ollama") or {}
    metrics = data.get("metrics") or {}
    ram = metrics.get("ram") or {}
    gpu = metrics.get("gpu") or {}
    claim = data.get("active_claim") or {}
    orch_on = bool(data.get("orchestrator_control_enabled", True))
    installed = list(ollama.get("installed_models") or [])
    loaded = list(ollama.get("loaded_models") or [])

    lines = [
        f"Node:          {data.get('node_name', '?')} ({data.get('node_id', '?')})",
        f"Agent:         ONLINE",
        f"Orchestration: {'ENABLED (remote tasks allowed)' if orch_on else 'DISABLED (local-only; remote HTTP 403)'}",
        f"Ollama:        {str(ollama.get('service_state', 'unknown')).upper()}  ({ollama.get('url', '')})",
        f"Loaded Model:  {', '.join(loaded) if loaded else '(none)'}",
        f"Installed:     {len(installed)} model(s)" + (f" -> {', '.join(installed)}" if installed else ""),
        f"CPU / RAM:     {metrics.get('cpu_percent', 0.0)}%  |  {ram.get('used_gb', 0.0)}/{ram.get('total_gb', 0.0)} GB ({ram.get('percent', 0.0)}%)",
    ]
    if gpu.get("available"):
        lines.append(
            f"GPU:           {gpu.get('name', 'GPU')}  util {gpu.get('util_percent', 0.0)}%  "
            f"VRAM {gpu.get('vram_used_gb', 0.0)}/{gpu.get('vram_total_gb', 0.0)} GB ({gpu.get('vram_percent', 0.0)}%)"
        )
    if metrics.get("temp_c") is not None:
        lines.append(f"Temp:          {metrics.get('temp_c')} C")
    if claim:
        lines.append(f"Active Claim:  {claim.get('user', '?')}  task={claim.get('task', '-')}")
    orchs = data.get("orchestrators") or []
    if orchs:
        names = ", ".join(f"{o.get('name', o.get('ip'))} ({o.get('last_action', 'poll')})" for o in orchs[:4])
        lines.append(f"Orchestrators: {names}")
    return "\n".join(lines)


def _print_result(code: int, body: dict[str, Any], ok_msg: str = "") -> int:
    if code == 200 and body.get("ok", True):
        print(ok_msg or body.get("message") or "OK")
        return 0
    print(f"ERROR: {body.get('error') or f'HTTP {code}'}", file=sys.stderr)
    return 1


def _cmd_agent(action: str) -> int:
    sc = _detect_agent_unit_scope()
    is_system = len(sc) == 1
    unit = "fleet-node-agent.service"
    if action == "logs":
        cmd = (["sudo"] if is_system and os.geteuid() != 0 else []) + [
            "journalctl",
            *([] if is_system else ["--user"]),
            "-u",
            unit,
            "-n",
            "50",
            "--no-pager",
        ]
        return subprocess.call(cmd)
    if action in ("start", "stop", "restart") and is_system and os.geteuid() != 0:
        sc = ["sudo"] + sc
    return subprocess.call(sc + [action, unit])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fleet-node",
        description="Headless CLI to control an OpenCode Fleet v2 Worker Node (no UI required).",
    )
    parser.add_argument("--agent-url", default="", help="Override local node agent URL (default: http://127.0.0.1:9100)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show node status, orchestration state, models, and metrics")
    p_status.add_argument("--json", action="store_true", help="Output raw JSON")

    sub.add_parser("enable", help="Enable orchestrator control (allow remote fleet tasks)")
    sub.add_parser("disable", help="Disable orchestrator control (local-only mode)")

    p_start = sub.add_parser("start", help="Start Ollama service")
    p_start.add_argument("--model", default="", help="Optional model to load after starting")

    sub.add_parser("stop", help="Unload active models and stop Ollama service")

    p_restart = sub.add_parser("restart", help="Restart Ollama service")
    p_restart.add_argument("--model", default="", help="Optional model to load after restarting")

    p_models = sub.add_parser("models", help="List installed & loaded Ollama models")
    p_models.add_argument("--json", action="store_true", help="Output JSON")

    p_model = sub.add_parser("model", aliases=["load"], help="Load/switch the active Ollama model")
    p_model.add_argument("name", help="Ollama model name (e.g. qwen2.5-coder:14b)")

    p_unload = sub.add_parser("unload", help="Unload active Ollama model (or a specific model)")
    p_unload.add_argument("name", nargs="?", default="", help="Optional model name")

    sub.add_parser("probe", help="Probe node agent health and RTT")

    p_agent = sub.add_parser("agent", help="Manage fleet-node-agent.service (start/stop/restart/status/logs)")
    p_agent.add_argument("action", choices=["start", "stop", "restart", "status", "logs"])

    args = parser.parse_args(argv)
    base = (args.agent_url or _agent_base()).rstrip("/")

    if args.command == "agent":
        return _cmd_agent(args.action)

    if args.command == "probe":
        t0 = time.monotonic()
        code, body = _http_json(base, "/health", timeout=3.0)
        rtt = round((time.monotonic() - t0) * 1000.0, 1)
        if code == 200 and body.get("ok"):
            print(f"OK  {body.get('node_name') or body.get('node_id')} ({base})  {rtt} ms")
            return 0
        print(f"FAIL  {body.get('error') or f'HTTP {code}'}", file=sys.stderr)
        return 1

    if args.command == "status":
        code, body = _http_json(base, "/v1/status?peers=0", timeout=5.0)
        if code != 200:
            return _print_result(code, body)
        if args.json:
            print(json.dumps(body, indent=2))
        else:
            print(_format_status(body))
        return 0

    if args.command == "enable":
        code, body = _http_json(base, "/v1/control", "POST", {"orchestrator_control_enabled": True}, timeout=5.0)
        return _print_result(code, body, "Orchestration ENABLED (remote orchestrator requests allowed).")

    if args.command == "disable":
        code, body = _http_json(base, "/v1/control", "POST", {"orchestrator_control_enabled": False}, timeout=5.0)
        return _print_result(code, body, "Orchestration DISABLED (local-only; remote requests rejected with HTTP 403).")

    if args.command == "start":
        payload = {"model": args.model} if args.model else {}
        code, body = _http_json(base, "/v1/ollama/start", "POST", payload, timeout=120.0)
        return _print_result(code, body)

    if args.command == "stop":
        code, body = _http_json(base, "/v1/ollama/stop", "POST", {}, timeout=30.0)
        return _print_result(code, body)

    if args.command == "restart":
        _http_json(base, "/v1/ollama/stop", "POST", {}, timeout=30.0)
        payload = {"model": args.model} if args.model else {}
        code, body = _http_json(base, "/v1/ollama/start", "POST", payload, timeout=120.0)
        return _print_result(code, body)

    if args.command == "models":
        code, body = _http_json(base, "/v1/status?peers=0", timeout=5.0)
        if code != 200:
            return _print_result(code, body)
        ollama = body.get("ollama") or {}
        installed = list(ollama.get("installed_models") or [])
        loaded = set(ollama.get("loaded_models") or [])
        if args.json:
            print(json.dumps({"installed": installed, "loaded": sorted(loaded)}, indent=2))
            return 0
        if not installed:
            print("(no installed models found — is Ollama running?)")
            return 0
        for m in installed:
            mark = "* [LOADED]" if m in loaded else " "
            print(f"  {mark} {m}")
        return 0

    if args.command in ("model", "load"):
        code, body = _http_json(base, "/v1/ollama/model", "POST", {"model": args.name}, timeout=120.0)
        return _print_result(code, body, f"Loaded model: {args.name}")

    if args.command == "unload":
        payload = {"model": args.name} if args.name else {}
        code, body = _http_json(base, "/v1/ollama/unload", "POST", payload, timeout=30.0)
        return _print_result(code, body)

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
