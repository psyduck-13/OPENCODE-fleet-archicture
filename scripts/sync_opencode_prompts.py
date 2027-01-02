#!/usr/bin/env python3
"""Single-source-of-truth sync for OpenCode Fleet prompts & pcb-design skill.

Syncs:
  1. opencode/prompts/*.md -> ~/.config/opencode/prompts/*.md
  2. opencode/prompts/{plan,execute,analyze,assign}.md -> ~/.config/opencode/opencode.json['agents'][k]['system']
  3. opencode/skills/pcb-design/** -> ~/.config/opencode/skills/pcb-design/**
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile

REPO = Path(__file__).resolve().parent.parent
SRC_PROMPTS = REPO / "opencode" / "prompts"
DST_PROMPTS = Path.home() / ".config" / "opencode" / "prompts"
OPENCODE_JSON = Path.home() / ".config" / "opencode" / "opencode.json"
SRC_SKILL = REPO / "opencode" / "skills" / "pcb-design"
DST_SKILL = Path.home() / ".config" / "opencode" / "skills" / "pcb-design"

AGENT_MAP = {
    "fleet-plan": "plan.md",
    "fleet-execute": "execute.md",
    "fleet-analyze": "analyze.md",
    "fleet-assign": "assign.md",
}


def sync_all() -> dict[str, int]:
    DST_PROMPTS.mkdir(parents=True, exist_ok=True)
    p_count = 0
    for src in sorted(SRC_PROMPTS.glob("*.md")):
        shutil.copy2(src, DST_PROMPTS / src.name)
        p_count += 1

    oc_updated = 0
    if OPENCODE_JSON.is_file():
        cfg = json.loads(OPENCODE_JSON.read_text(encoding="utf-8"))
        agents = cfg.setdefault("agents", {})
        for agent_name, fname in AGENT_MAP.items():
            sp = SRC_PROMPTS / fname
            if sp.is_file() and agent_name in agents and isinstance(agents[agent_name], dict):
                txt = sp.read_text(encoding="utf-8").strip()
                if agents[agent_name].get("system") != txt:
                    agents[agent_name]["system"] = txt
                    oc_updated += 1
        fd, tmp = tempfile.mkstemp(dir=str(OPENCODE_JSON.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
                f.write("\n")
            os.replace(tmp, OPENCODE_JSON)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    s_count = 0
    for src in sorted(SRC_SKILL.rglob("*")):
        if src.is_file():
            rel = src.relative_to(SRC_SKILL)
            dst = DST_SKILL / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            s_count += 1

    return {"prompts": p_count, "opencode_agents_updated": oc_updated, "skill_files": s_count}


if __name__ == "__main__":
    print(json.dumps(sync_all()))
