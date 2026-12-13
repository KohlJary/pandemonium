"""Who the daemons are: one file per instance at ~/.config/pandemonium/instances/NAME.json.

  {"cwd": "~/robokohl",          required: where it works (its CLAUDE.md and memory come from here)
   "model": "claude-opus-5-5",   optional
   "persona": "persona.md",      optional: a file appended to Claude Code's system prompt (relative to the
                                 instances dir, or absolute)
   "page_config": {...},         optional: loud_cues etc. for this instance; never printed
   "autostart": true,            optional: pandemoniumd starts it at boot
   "tier": "familiar",           optional: "familiar" (a persona, memory and hooks riding on Claude Code, bound
                                 to a person or a practice) or "daemon" (full daemon-core). Staying a familiar is
                                 by design. Shown in `pan ls`; nothing else reads it yet.
   "drop_tools": ["mcp__claude_ai_Gmail"],
                                 optional: tools, or whole MCP servers, left out of the session entirely (their
                                 definitions stop costing context). Applies from the worker's next start.
   "private": ["~/eris/data"]}   optional: this instance's own data. Any *other* instance reaching it waits for a
                                 person, whatever that one's policy allows.

The last session id lives in ~/.local/state/pandemonium/NAME.json so a restarted instance resumes it, unless
its persona, model or cwd changed: then it starts a new session seeded with the old one's page table.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from . import wire

NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def instances_dir() -> Path:
    return wire.config_dir() / "instances"


def names() -> list:
    d = instances_dir()
    return sorted(p.stem for p in d.glob("*.json") if NAME.fullmatch(p.stem)) if d.is_dir() else []


def load(name: str) -> dict:
    if not NAME.fullmatch(name or ""):
        raise ValueError(f"bad instance name: {name!r}")
    spec = json.loads((instances_dir() / f"{name}.json").read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or not spec.get("cwd"):
        raise ValueError(f"{name}: an instance needs a cwd")
    spec["cwd"] = os.path.expanduser(spec["cwd"])
    if spec.get("persona"):
        p = Path(os.path.expanduser(spec["persona"]))
        p = p if p.is_absolute() else instances_dir() / p
        spec["persona_text"] = p.read_text(encoding="utf-8")
    spec["persona_hash"] = persona_hash(spec)
    st = state(name)
    if st.get("sid"):
        # A resumed session carries its old instructions in its own turns, and they outweigh a new persona
        # (RoboKohl, 2026-12-13). When the persona, model or cwd changed, start a new session seeded with the
        # old one's page table instead. State from before this check has no hash: it's taken as current.
        if st.get("persona_hash", spec["persona_hash"]) == spec["persona_hash"]:
            spec["sid"] = st["sid"]
        else:
            spec["previous_sid"] = st["sid"]
    return spec


def persona_hash(spec: dict) -> str:
    blob = json.dumps([spec.get("persona_text"), spec.get("model"), spec.get("cwd")])
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def state(name: str) -> dict:
    try:
        return json.loads((wire.state_dir() / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(name: str, **kw) -> None:
    d = wire.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    st = state(name)
    st.update(kw)
    tmp = d / f".{name}.json.tmp"
    tmp.write_text(json.dumps(st), encoding="utf-8")
    os.replace(tmp, d / f"{name}.json")
