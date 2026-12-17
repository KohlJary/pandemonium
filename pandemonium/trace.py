"""A familiar's ask as a house turn trace: the same shape daemon-core's loop sessions read as (cass-vessel
backend/turn_trace.py), so Babelr renders both and analysis reads both.

The shape is turn-trace-1.schema.json beside this file, a byte-identical copy of cass-vessel's
docs/schemas/turn-trace-1.schema.json; tests/test_trace.py pins its sha256 with the same constant the vessel's
tests use, so a change to one copy fails until both change together.

The supervisor folds each ask's stream into one trace (Builder): started, then text and tool events as steps,
then done or error, then the context breakdown the worker sends after done. What the stream doesn't carry stays
null, never guessed: tool results (the stream has a brief of each call's input, not what came back) and tokens
per step. The context is names, paths and token counts, the same metadata the map shows; no prompt or file text.
Finished traces go to the watchers as {"ev": "trace"} and to STATE/traces/<name>/<date>.jsonl (0600).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import wire

SCHEMA = "house.turn-trace/1"
SCHEMA_FILE = Path(__file__).with_name("turn-trace-1.schema.json")


def schema() -> dict:
    return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


def schema_sha256() -> str:
    return hashlib.sha256(SCHEMA_FILE.read_bytes()).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _int(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def sections(context: dict | None) -> dict:
    """The worker's context breakdown (pane.context(): /context usage plus the init frame) as trace sections."""
    ctx = context or {}
    usage = ctx.get("usage") or {}
    out: list = []
    for sec in usage.get("systemPromptSections") or []:
        out.append({"section": str(sec.get("name") or "?"), "group": "system prompt", "tokens": _int(sec.get("tokens"))})
    for m in usage.get("memoryFiles") or []:
        p = str(m.get("path") or "")
        out.append({"section": Path(p).name or "?", "group": "CLAUDE.md and memory", "tokens": _int(m.get("tokens")),
                    "items": [{"source": "file", "id": p}] if p else []})
    st = usage.get("systemTools")
    if st is not None:
        out.append({"section": f"built-in tools ({len(st)})", "group": "tools",
                    "tokens": sum(int(t.get("tokens") or 0) for t in st)})
    mcp = [t for t in usage.get("mcpTools") or [] if t.get("isLoaded") is not False]
    if mcp:
        out.append({"section": f"mcp tools ({len(mcp)})", "group": "tools",
                    "tokens": sum(int(t.get("tokens") or 0) for t in mcp)})
    for key in ("skills", "agents"):
        v = usage.get(key)
        tokens = (v.get("tokens") if isinstance(v, dict) else
                  sum(int(a.get("tokens") or 0) for a in v) if isinstance(v, list) else None)
        if v is not None:
            out.append({"section": key, "group": "skills and agents", "tokens": _int(tokens)})
    return {"sections": out, "cut": [], "total_tokens": _int(usage.get("totalTokens")),
            "window_tokens": _int(usage.get("maxTokens"))}


class Builder:
    """One ask's trace, fed the supervisor's events in order."""

    def __init__(self, agent: str, turn: str, text: str | None, session: str | None = None,
                 model: str | None = None):
        self.t = {
            "schema": SCHEMA, "source": "pandemonium", "agent": agent, "turn": turn, "session": session,
            "kind": "ask", "trigger": None, "started_at": now(), "ended_at": None, "model": model,
            "input": ({"text": text, "hash": hashlib.sha256(text.encode()).hexdigest()[:16], "chars": len(text)}
                      if text is not None else None),
            "context": {"sections": [], "cut": []},
            "steps": [], "end": {"status": "completed", "reason": None, "error": None, "reply": None},
            "tokens": {"input": None, "output": None, "cache_read": None, "cache_write": None},
        }
        self.ended = False

    def _step(self, text: str = "") -> dict:
        s = {"n": len(self.t["steps"]) + 1, "at": now(), "text": text, "tool_calls": [], "tool_results": None,
             "tokens": None}
        self.t["steps"].append(s)
        return s

    def feed(self, ev: dict) -> None:
        kind = ev.get("ev")
        if kind == "text":
            self._step(str(ev.get("text") or ""))
        elif kind == "tool":
            step = self.t["steps"][-1] if self.t["steps"] else self._step()
            step["tool_calls"].append({"id": None, "name": str(ev.get("tool") or "?"), "input": ev.get("input")})
        elif kind == "reincarnated":
            self.t["trigger"] = "reincarnated"

    def end(self, ev: dict) -> None:
        self.ended = True
        self.t["ended_at"] = now()
        if ev.get("sid"):
            self.t["session"] = ev["sid"]
        if ev.get("ev") == "error":
            killed = ev.get("killed")
            self.t["end"] = {"status": "interrupted" if killed else "error", "reason": "kill switch" if killed else None,
                             "error": ev.get("error"), "reply": None}
        else:
            self.t["end"]["reply"] = ev.get("reply")

    def finish(self, context: dict | None = None) -> dict:
        if context is not None:
            self.t["context"] = sections(context)
        return self.t


def save(trace: dict, state_dir: Path | None = None) -> Path:
    """Append it to STATE/traces/<agent>/<UTC date>.jsonl, readable by its owner only."""
    d = (state_dir or wire.state_dir()) / "traces" / trace["agent"]
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{time.strftime('%Y-%m-%d', time.gmtime())}.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(trace, ensure_ascii=False) + "\n")
    return path
