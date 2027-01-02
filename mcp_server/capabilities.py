"""Live Fleet & Per-Skill Capability Manifest builder.

Combines static per-skill `CAPABILITIES.json` documents (what actions CAN and CANNOT
be worked upon) with live runtime probes (installed CLI tools, enabled MCP domains,
online/enabled endpoints, agentic vs direct-HTTP execution envelopes) so Planning
Analysis Mode and Autonomous AI Replanning always reason against ground truth.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from typing import Any

from mcp_server.executor import MAX_CONTEXT_FILE_CHARS, MAX_TOTAL_CONTEXT_CHARS
from orchestrator.fleet_client import FleetClient
from orchestrator.state import PROJECT_ROOT

_SKILL_DIRS = (
    PROJECT_ROOT / "opencode" / "skills",
    Path.home() / ".config" / "opencode" / "skills",
)


def load_skill_capabilities(skill_names: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """Load `CAPABILITIES.json` manifests from repo (fallback to ~/.config/opencode/skills)."""
    out: dict[str, dict[str, Any]] = {}
    want = {str(s).strip().lower() for s in (skill_names or []) if str(s).strip()}
    for base in _SKILL_DIRS:
        if not base.is_dir():
            continue
        for sub in sorted(base.iterdir()):
            if not sub.is_dir():
                continue
            cap_file = sub / "CAPABILITIES.json"
            if not cap_file.is_file():
                continue
            try:
                data = json.loads(cap_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            sname = str(data.get("skill") or sub.name).strip().lower()
            if want and sname not in want:
                continue
            if sname not in out:
                out[sname] = data
    return out


def _detect_cli_tools() -> dict[str, bool]:
    tools = (
        "python3",
        "kicad-cli",
        "freecadcmd",
        "blender",
        "node",
        "npm",
        "pytest",
        "opencode",
        "agy",
        "git",
    )
    return {t: bool(shutil.which(t)) for t in tools}


def build_live_capability_manifest(
    client: FleetClient | None = None,
    *,
    include_local_probe: bool = True,
) -> dict[str, Any]:
    """Build the complete live Capability Manifest for planning, analysis, and replanning."""
    fc = client or FleetClient()
    st = fc.store.read()
    en_online = st.get("enabled_online_endpoints") or {}
    en_domains = st.get("enabled_domains") or {}
    sel_models = st.get("selected_models") or {}
    cli_tools = _detect_cli_tools()

    endpoints: list[dict[str, Any]] = []
    if en_online.get("openai", True):
        endpoints.append({
            "id": "openai",
            "label": "OpenAI GPT",
            "kind": "agentic_cli",
            "model": str(sel_models.get("openai") or "gpt-6.2-sol"),
            "can_read_disk": True,
            "context_limit_chars": None,
            "max_target_files": 4,
            "timeout_s": 300,
        })
    if en_online.get("antigravity", True) and (cli_tools.get("agy") or (Path.home() / ".local/bin/agy").is_file()):
        endpoints.append({
            "id": "agy-cli",
            "label": "Antigravity (agy)",
            "kind": "agentic_cli",
            "model": str(sel_models.get("antigravity") or "default (agy)"),
            "can_read_disk": True,
            "context_limit_chars": None,
            "max_target_files": 4,
            "timeout_s": 300,
        })
    if en_online.get("nemotron", True):
        endpoints.append({
            "id": "nemotron",
            "label": "NVIDIA NIM",
            "kind": "agentic_cli",
            "model": str(sel_models.get("nemotron") or "nvidia/nemotron-3.5-lightning-30b-a3b"),
            "can_read_disk": True,
            "context_limit_chars": None,
            "max_target_files": 2,
            "timeout_s": 180,
            "note": "Avoid 3+ file megatasks (prone to 180s timeout)",
        })
    if en_online.get("deepseek", True):
        endpoints.append({
            "id": "deepseek",
            "label": "DeepSeek DGX",
            "kind": "direct_http",
            "model": str(sel_models.get("deepseek") or "DeepSeek-V4.1-Flash-1214"),
            "can_read_disk": False,
            "context_limit_chars": MAX_TOTAL_CONTEXT_CHARS,
            "max_file_chars": MAX_CONTEXT_FILE_CHARS,
            "max_target_files": 2,
            "timeout_s": 180,
        })

    if include_local_probe:
        try:
            for n in fc.get_all_nodes(timeout=1.5):
                if (
                    n.get("online")
                    and n.get("enabled_by_user")
                    and n.get("ollama_status") == "active"
                    and (n.get("orchestrator_control_enabled") or not n.get("agent_online"))
                ):
                    loaded = list(n.get("loaded_models") or [])
                    installed = list(n.get("installed_models") or [])
                    endpoints.append({
                        "id": str(n.get("id") or ""),
                        "label": str(n.get("name") or n.get("id") or ""),
                        "kind": "direct_http",
                        "model": loaded[0] if loaded else (installed[0] if installed else ""),
                        "can_read_disk": False,
                        "context_limit_chars": MAX_TOTAL_CONTEXT_CHARS,
                        "max_file_chars": MAX_CONTEXT_FILE_CHARS,
                        "max_target_files": 2,
                        "timeout_s": 180,
                    })
        except Exception:
            pass

    skills = load_skill_capabilities()
    return {
        "cli_tools": cli_tools,
        "enabled_domains": dict(en_domains),
        "endpoints": endpoints,
        "limits": {
            "max_target_files_recommended": 2,
            "max_direct_http_context_chars": MAX_TOTAL_CONTEXT_CHARS,
            "max_direct_http_file_chars": MAX_CONTEXT_FILE_CHARS,
            "active_timeout_s": 300,
            "idle_timeout_s": 90,
        },
        "skills": skills,
    }


def format_capabilities_for_prompt(manifest: dict[str, Any]) -> str:
    """Render a compact, readable Capability Manifest section for LLM prompts."""
    lines: list[str] = ["=== FLEET CAPABILITY MANIFEST (WHAT THIS SETUP CAN & CANNOT DO) ==="]
    tools = manifest.get("cli_tools") or {}
    installed = [k for k, v in tools.items() if v]
    missing = [k for k, v in tools.items() if not v]
    lines.append(f"Installed CLI tools: {', '.join(installed) or 'none'}")
    if missing:
        lines.append(f"Unavailable CLI tools: {', '.join(missing)}")
    doms = manifest.get("enabled_domains") or {}
    lines.append("Enabled MCP domains: " + (", ".join(k for k, v in doms.items() if v) or "coding only"))

    lines.append("\nAvailable Endpoints:")
    for ep in manifest.get("endpoints") or []:
        if ep.get("can_read_disk"):
            cap = f"agentic CLI (reads full disk), <= {ep.get('max_target_files', 2)} target_files"
        else:
            cap_kb = max(1, int(ep.get("context_limit_chars") or MAX_TOTAL_CONTEXT_CHARS) // 1000)
            cap = f"direct HTTP (NO disk tools), <= {cap_kb}KB context, <= {ep.get('max_target_files', 2)} target_files"
        lines.append(f"  - `{ep['id']}` ({ep.get('label')}, model `{ep.get('model')}`): {cap}")

    skills = manifest.get("skills") or {}
    if skills:
        lines.append("\nSkill CAN / CANNOT Matrix:")
        for sname, sdata in skills.items():
            can_s = ", ".join(list(sdata.get("supported_actions") or [])[:8])
            cant_s = ", ".join(list(sdata.get("unsupported_actions") or [])[:6])
            lines.append(f"  - [{sname}] CAN: {can_s}")
            lines.append(f"    [{sname}] CANNOT: {cant_s}")
    lines.append("=== END CAPABILITY MANIFEST ===")
    return "\n".join(lines)
