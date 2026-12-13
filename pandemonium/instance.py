"""One daemon instance: a worker process that pandemoniumd starts and keeps alive. It owns one Pane (one SDK
session, with reincarnation) and talks to the supervisor in JSON lines on stdin/stdout.

  python -m pandemonium.instance NAME     (run by pandemoniumd, not by hand)

From the supervisor: {"op": "ask", "id", "text"} | {"op": "perm_answer", "pid", "allow", "why"?}
                     | {"op": "interrupt"}
To the supervisor:   {"ev": "ready", "sid"} | {"ev": "started", "id"} | {"ev": "text", "id", "text"} | {"ev": "perm", "pid", "tool", "input"}
                     | {"ev": "reincarnated", "from", "left"} | {"ev": "done", "id", "reply", "sid"}
                     | {"ev": "error", "id", "error"}

Asks run one at a time, in order. Every tool call Claude Code would ask about goes up as a "perm" event and
waits for an answer from a person at a client; the supervisor denies it when nobody answers in time.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid

from . import wire
from .registry import load


class Worker:
    def __init__(self, name: str, out=None):
        self.name = name
        self.spec = load(name)
        self.out = out or sys.stdout.buffer
        self.waiting: dict = {}  # pid -> future
        self.current: str | None = None
        self.gate_why: dict = {}  # tool_use_id -> why the permission layer sent it to a person
        self.attached: str | None = None  # the folder pan was launched in, for this session

    def emit(self, **ev) -> None:
        self.out.write(wire.dumps(ev))
        self.out.flush()

    async def can_use_tool(self, tool_name, tool_input, context):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
        pid = uuid.uuid4().hex[:12]
        fut = asyncio.get_running_loop().create_future()
        self.waiting[pid] = fut
        why = self.gate_why.pop(getattr(context, "tool_use_id", None), None)
        self.emit(ev="perm", pid=pid, id=self.current, tool=tool_name, input=tool_input,
                  **({"why": why} if why else {}))
        try:
            ans = await fut
        finally:
            self.waiting.pop(pid, None)
        if ans.get("allow"):
            return PermissionResultAllow()
        return PermissionResultDeny(message=ans.get("why") or "A person declined this tool call.")

    async def pre_tool(self, hook_input, tool_use_id, context):
        """The permission layer (policy.py), before Claude Code's own rules. The policy is reread on every
        call, so a person's edit applies at once."""
        from . import policy
        tool, tool_input = hook_input.get("tool_name", ""), hook_input.get("tool_input") or {}
        decision, why = policy.decide(tool, tool_input, policy.load(self.name), self.spec["cwd"], self.attached,
                                      hook_input.get("cwd"), policy.others_private(self.name))
        if decision is None:
            return {}
        if decision != "allow":
            self.emit(ev="policy", id=self.current, tool=tool, decision=decision, why=why)
        if decision == "ask":
            self.gate_why[hook_input.get("tool_use_id") or tool_use_id] = why
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                       "permissionDecisionReason": f"Pandemonium: {why}"}}

    async def attach(self, pane, here: str) -> None:
        """Work in the folder a person launched pan in, from the familiar's own home (its CLAUDE.md, memory and
        hooks still load). One folder per session: a different one starts a new session seeded with the page
        table, so two projects' threads never blend. The home folder (or ~, or /) means no folder."""
        from . import policy
        real = os.path.realpath(os.path.expanduser(here))
        new = real if policy.attachable(real) and real != os.path.realpath(self.spec["cwd"]) else None
        if new == self.attached:
            return
        old = pane.sid
        self.attached, pane.add_dirs = new, ([new] if new else [])
        where = new or "your home folder only"
        if old:
            await pane.renew(self.renewal_seed(pane.cfg, old, f"a person attached you to {where}"))
            self.emit(ev="reincarnated", id=self.current, **{"from": old, "left": [], "renewed": True})
        else:
            await pane.close()
        self.emit(ev="attached", id=self.current, here=new)

    async def fork_before(self, pane, h: str) -> None:
        """The next ask continues from just before run h: that run and everything after it become pages."""
        from daedalus_hookkit import pages as pg
        from . import reincarnate as rc
        from .pane import transcript_path
        path = transcript_path(self.spec["cwd"], pane.sid)
        ix = pg.update(pane.sid, path, pane.cfg)
        pairs = pg.flagged_runs(pane.sid, ix, pane.cfg)
        k = next((i for i, (r, _) in enumerate(pairs) if pg.handle(pane.sid, r) == h), None)
        if k is None:
            self.emit(ev="error", error=f"no run {h}")
            return
        fork_at = rc.fork_point(ix, pairs[k][0])
        left = [pg.handle(pane.sid, r) for r, _ in pairs[k:]]
        table = pg.pages(pane.sid, ix, pane.cfg, before_seg=ix["seg"] + 1) or "(no pages)"
        seed = (f"[Pandemonium: Kohl reincarnated you from just before page {h}. That page and everything after "
                f"it were left behind ({', '.join(left)}); any of them can be recalled by handle, loud ones only "
                f"if Kohl raises them.]\n\n{table}")
        old = pane.sid
        if fork_at:
            pane.fork = (old, fork_at, seed)
        else:
            await pane.renew(seed)
        self.emit(ev="reincarnated", **{"from": old, "left": left, "fork_at": fork_at})

    def make_pane(self):
        from .pane import Pane
        from daedalus_hookkit import pages as pg
        cfg = pg.config()
        cfg.update(self.spec.get("page_config") or {})
        return Pane(self.spec["cwd"], self.spec.get("model"), cfg, can_use_tool=self.can_use_tool,
                    persona=self.spec.get("persona_text"), sid=self.spec.get("sid"),
                    drop_tools=self.spec.get("drop_tools"),
                    on_event=lambda kind, info: self.emit(ev=kind, id=self.current, **info))

    def renewal_seed(self, cfg, old: str | None = None, why: str = "your instructions changed") -> str | None:
        """The first words of a session that replaces an old one: the old page table."""
        old = old or self.spec.get("previous_sid")
        if not old:
            return None
        from daedalus_hookkit import pages as pg
        from .pane import transcript_path
        path = transcript_path(self.spec["cwd"], old)
        table = ""
        if path.is_file():
            ix = pg.update(old, path, cfg)
            table = pg.pages(old, ix, cfg, before_seg=ix["seg"] + 1)
        return (f"[Pandemonium: {why}, so this is a new session. The previous one was "
                f"{old[:8]}; its page table follows, and any page can be recalled by handle. Loud runs stay "
                "pointers: load one only if the user raises it.]\n\n" + (table or "(no pages)"))

    async def run(self, reader) -> None:
        from claude_agent_sdk import HookMatcher
        pane = self.make_pane()
        pane.hooks = {"PreToolUse": [HookMatcher(matcher=None, hooks=[self.pre_tool])]}
        pane.seed = self.renewal_seed(pane.cfg)
        asks: asyncio.Queue = asyncio.Queue()

        async def serve():
            while True:
                req = await asks.get()
                self.current = req.get("id")
                self.emit(ev="started", id=self.current)
                try:
                    if req.get("here") is not None:
                        await self.attach(pane, req["here"])
                    reply = await pane.send(str(req.get("text") or ""))
                    self.emit(ev="done", id=self.current, reply=reply, sid=pane.sid,
                              persona_hash=self.spec.get("persona_hash"))
                    try:
                        self.emit(ev="context", id=self.current, context=await pane.context())
                    except Exception as e:  # the breakdown is a nicety; never fail an ask over it
                        self.emit(ev="context", id=self.current, context={"usage_error": type(e).__name__})
                except Exception as e:  # one failed ask must not take the instance down
                    self.emit(ev="error", id=self.current, error=f"{type(e).__name__}: {e}")
                self.current = None

        task = asyncio.create_task(serve())
        self.emit(ev="ready", sid=pane.sid)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                msg = wire.loads(line)
                if not msg:
                    continue
                if msg.get("op") == "ask":
                    await asks.put(msg)
                elif msg.get("op") == "interrupt":
                    if self.current and pane.client is not None:
                        await pane.client.interrupt()
                elif msg.get("op") == "renew":
                    if self.current:
                        self.emit(ev="error", error="busy: renew when it's idle")
                    elif pane.sid:
                        old = pane.sid
                        await pane.renew(self.renewal_seed(pane.cfg, old, "a person reincarnated you from the cockpit"))
                        self.emit(ev="reincarnated", **{"from": old, "left": [], "renewed": True})
                elif msg.get("op") == "fork_before":
                    if self.current:
                        self.emit(ev="error", error="busy: reincarnate when it's idle")
                    elif pane.sid:
                        await self.fork_before(pane, str(msg.get("handle") or ""))
                elif msg.get("op") == "perm_answer":
                    fut = self.waiting.get(msg.get("pid"))
                    if fut and not fut.done():
                        fut.set_result(msg)
        finally:
            task.cancel()
            await pane.close()


async def _stdin_reader():
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=wire.LIMIT)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    return reader


def main(argv=None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(json.dumps({"ev": "error", "error": "usage: python -m pandemonium.instance NAME"}))
        sys.exit(2)

    async def go():
        await Worker(argv[0]).run(await _stdin_reader())

    asyncio.run(go())


if __name__ == "__main__":
    main()
