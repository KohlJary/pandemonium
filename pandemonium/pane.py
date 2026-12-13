"""One pane: one Claude Agent SDK session on the logged-in Claude Code account (personal use; the token is
never touched here, the SDK runs the real CLI), with reincarnation as its only trick.

  python -m pandemonium.pane [--cwd DIR] [--model M] [--cues FILE]

Attended only: a tool call that needs permission is asked on this terminal. The permission layer that
would let a pane run unattended is step 5 of the spec, and it isn't here.

Auth: the pane runs on the Claude Code login (the plan), so it drops ANTHROPIC_API_KEY (and other API
auth variables) from its own process before starting the CLI; with one set, the CLI would bill the key
instead. Pass use_plan_login=False to keep them.

Loud cues and paths come from Daedalus's global config (`context.loud_cues`, `context.loud_paths`), or
from --cues, a JSON file {"loud_cues": [...], "loud_paths": [...]} that is read and never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow,
                              SystemMessage,
                              PermissionResultDeny, ResultMessage, TextBlock, ToolUseBlock,
                              project_key_for_directory)
from daedalus_hookkit import pages as pg

from . import reincarnate as rc


API_AUTH_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def use_plan_login() -> list:
    """Remove API auth variables from this process so the CLI uses the logged-in account. Returns the
    names removed (never the values)."""
    return [k for k in API_AUTH_VARS if os.environ.pop(k, None) is not None]


def transcript_path(cwd: str, sid: str) -> Path:
    return Path.home() / ".claude" / "projects" / project_key_for_directory(cwd) / f"{sid}.jsonl"


class Pane:
    def __init__(self, cwd: str, model: str | None = None, cfg: dict | None = None, can_use_tool=None,
                 setting_sources=("user", "project", "local"), on_event=None, plan_login=True,
                 persona: str | None = None, sid: str | None = None, drop_tools: list | None = None):
        self.cwd = str(Path(cwd).resolve())
        self.model = model
        self.cfg = cfg or pg.config()
        self.can_use_tool = can_use_tool
        self.setting_sources = list(setting_sources)
        self.on_event = on_event or (lambda kind, info: None)
        self.sid: str | None = sid
        self.persona = persona  # appended to Claude Code's system prompt
        self.seed: str | None = None  # put before the first prompt of a new session
        self.client: ClaudeSDKClient | None = None
        self.lives: list = []  # [{"from": sid, "to": sid, "left": [handles], "fork_at": uuid}]
        self.dropped_auth = use_plan_login() if plan_login else []
        self.hooks: dict | None = None  # SDK hooks, e.g. the permission layer's PreToolUse
        self.add_dirs: list = []  # a folder a person attached by launching pan there
        self.fork: tuple | None = None  # (old sid, fork_at uuid, seed): the next send starts there
        self.drop_tools = list(drop_tools or [])  # tools or whole MCP servers ("mcp__claude_ai_Gmail") left out
        self.init: dict = {}  # the session's init frame (tools, MCP servers and their status, plugins)

    def _options(self, **kw) -> ClaudeAgentOptions:
        if self.persona:
            kw.setdefault("system_prompt", {"type": "preset", "preset": "claude_code", "append": self.persona})
        if self.hooks:
            kw.setdefault("hooks", self.hooks)
        if self.add_dirs:
            kw.setdefault("add_dirs", list(self.add_dirs))
        if self.drop_tools:
            kw.setdefault("disallowed_tools", list(self.drop_tools))
        return ClaudeAgentOptions(cwd=self.cwd, model=self.model, can_use_tool=self.can_use_tool,
                                  setting_sources=self.setting_sources, **kw)

    async def _connect(self, **kw) -> None:
        if self.client is not None:
            await self.client.disconnect()
        self.client = ClaudeSDKClient(options=self._options(**kw))
        await self.client.connect()

    def check(self, prompt: str):
        """(cut run, loud handles) when this prompt should start a new life, else None."""
        if not self.sid:
            return None
        path = transcript_path(self.cwd, self.sid)
        if not path.is_file():
            return None
        ix = pg.update(self.sid, path, self.cfg)
        hits = rc.loud_in_tail(self.sid, ix, prompt, self.cfg)
        if not hits:
            return None
        return ix, hits[0][0], [pg.handle(self.sid, r) for r, _ in hits]

    async def send(self, prompt: str) -> str:
        """Send one user message; returns the reply text. Reincarnates first when it should."""
        hit = self.check(prompt)
        if hit:
            ix, cut, handles = hit
            fork_at = rc.fork_point(ix, cut)
            text = rc.seed(self.sid, ix, self.cfg, cut)
            old = self.sid
            if fork_at:
                await self._connect(resume=old, resume_session_at=fork_at, fork_session=True)
            else:
                await self._connect()
            self.lives.append({"from": old, "left": handles, "fork_at": fork_at})
            self.on_event("reincarnated", {"from": old, "left": handles, "fork_at": fork_at})
            prompt = text + "\n\n" + prompt
        elif self.fork:
            old, fork_at, seed = self.fork
            self.fork = None
            await self._connect(resume=old, resume_session_at=fork_at, fork_session=True)
            prompt = seed + "\n\n" + prompt
        elif self.client is None:
            await self._connect(**({"resume": self.sid} if self.sid else {}))
        if self.seed and not self.sid:
            prompt, self.seed = self.seed + "\n\n" + prompt, None
        await self.client.query(prompt)
        out = []
        async for msg in self.client.receive_response():
            if isinstance(msg, SystemMessage) and msg.subtype == "init":
                self.init = dict(msg.data or {})
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, TextBlock):
                        out.append(b.text)
                        self.on_event("text", {"text": b.text})
                    elif isinstance(b, ToolUseBlock):
                        self.on_event("tool", {"tool": b.name, "input": brief(b.input)})
            elif isinstance(msg, ResultMessage):
                if self.lives and "to" not in self.lives[-1]:
                    self.lives[-1]["to"] = msg.session_id
                self.sid = msg.session_id
        return "\n".join(out)

    async def context(self) -> dict:
        """What the base of the context is made of, as names, paths and token counts (the /context data), plus
        the init frame's MCP status. Metadata only: no prompt or file text."""
        out: dict = {"init": {k: self.init.get(k) for k in ("mcp_servers", "plugins", "plugin_errors", "model")
                              if k in self.init}}
        if self.init.get("tools") is not None:
            out["init"]["tool_count"] = len(self.init["tools"])
        if self.client is None:
            return out
        try:
            usage = dict(await self.client.get_context_usage())
        except Exception as e:  # an older CLI, or not connected: the cockpit says "not reported"
            out["usage_error"] = f"{type(e).__name__}"
            return out
        for k in ("gridRows", "messageBreakdown"):
            usage.pop(k, None)
        out["usage"] = usage
        return out

    async def renew(self, seed: str | None) -> None:
        """Start the next message in a fresh session, seeded (reincarnate, or a new attached folder). The
        live connection goes too: kept, it would carry the old session on under the new seed."""
        self.lives.append({"from": self.sid, "left": [], "fork_at": None, "renewed": True})
        await self.close()
        self.sid, self.seed = None, seed

    async def close(self) -> None:
        if self.client is not None:
            await self.client.disconnect()
            self.client = None


def brief(tool_input, cap: int = 160) -> str:
    """One line of a tool call's input, for a person watching: the path or command first."""
    if isinstance(tool_input, dict):
        for k in ("command", "file_path", "path", "pattern", "url", "query", "description"):
            if tool_input.get(k):
                return str(tool_input[k])[:cap]
    return json.dumps(tool_input)[:cap]


async def ask_on_terminal(tool_name, tool_input, context):
    shown = json.dumps(tool_input)[:300]
    answer = await asyncio.to_thread(input, f"\n[allow {tool_name} {shown}? y/N] ")
    if answer.strip().lower() in ("y", "yes"):
        return PermissionResultAllow()
    return PermissionResultDeny(message="The user declined this tool call.")


async def repl(args) -> None:
    cfg = pg.config()
    if args.cues:
        cfg.update({k: v for k, v in json.loads(Path(args.cues).read_text()).items() if k in pg.DEFAULTS})

    def event(kind, info):
        print(f"\n[pandemonium: {kind}; left behind {', '.join(info['left'])}; forked from {info['from'][:8]}]",
              file=sys.stderr)

    pane = Pane(args.cwd, args.model, cfg, can_use_tool=ask_on_terminal, on_event=event)
    try:
        while True:
            try:
                line = await asyncio.to_thread(input, "\n> ")
            except EOFError:
                break
            if not line.strip():
                continue
            print(await pane.send(line))
    finally:
        await pane.close()


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="pandemonium.pane")
    ap.add_argument("--cwd", default=".")
    ap.add_argument("--model")
    ap.add_argument("--cues", help="JSON file with loud_cues / loud_paths (read, never printed)")
    asyncio.run(repl(ap.parse_args(argv)))


if __name__ == "__main__":
    main()
