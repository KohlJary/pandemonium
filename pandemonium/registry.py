"""Who the daemons are: one file per instance at ~/.config/pandemonium/instances/NAME.json.

  {"cwd": "~/robokohl",          required: where it works (its CLAUDE.md and memory come from here)
   "model": "claude-opus-5-5",   optional
   "persona": "persona.md",      optional: a file appended to Claude Code's system prompt (relative to the
                                 instances dir, or absolute)
   "page_config": {...},         optional: loud_cues etc. for this instance; never printed
   "autostart": true}            optional: pandemoniumd starts it at boot

The last session id lives in ~/.local/state/pandemonium/NAME.json so a restarted instance resumes it.
"""

from __future__ import annotations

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
    st = state(name)
    if st.get("sid"):
        spec["sid"] = st["sid"]
    return spec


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
