"""pandemoniumd: the supervisor. It keeps every daemon instance alive as its own worker process, so they
outlive any terminal, and serves thin clients (the `pan` CLI, the TUI to come) on a Unix socket only this
user can open.

  python -m pandemonium.daemon        (or the pandemoniumd user service)

Client requests, one JSON line each; replies are JSON lines, ending with {"ok": ...} or a stream:
  {"op": "ls"}                              instances: running, busy, queued, sid, restarts
  {"op": "start"|"stop"|"restart", "name"}
  {"op": "ask", "name", "text"}             streams that ask's events, ends with done/error
  {"op": "interrupt", "name"}               stop the instance's current turn
  {"op": "perms"}                           tool calls waiting on a person
  {"op": "answer", "pid", "allow", "why"?}  a person's answer to one
  {"op": "watch"}                           every event from every instance, until the client hangs up

Attended only (spec step 5 isn't built): every tool call Claude Code would ask about waits for a person at
a client, and is denied after perm_timeout seconds with nobody answering. The log keeps metadata (who,
what op, which tool, sizes), never message text.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import struct
import sys
import time
import uuid
from pathlib import Path

from . import bus, owners, pickup, registry, residents, trace, turns, wire

PERM_TIMEOUT = float(os.environ.get("PANDEMONIUM_PERM_TIMEOUT", "600"))
BACKOFF = (1, 2, 5, 15, 60)


def page_table(inst) -> str:
    """The context map of an instance's live session: handles and spans, loud runs as pointers only."""
    from daedalus_hookkit import pages as pg
    from .pane import transcript_path
    if not inst.sid:
        return "(no session yet)"
    spec = registry.load(inst.name)
    path = transcript_path(spec["cwd"], inst.sid)
    if not path.is_file():
        return "(no transcript yet)"
    cfg = pg.config()
    cfg.update(spec.get("page_config") or {})
    ix = pg.update(inst.sid, path, cfg)
    return pg.pages(inst.sid, ix, cfg, before_seg=ix["seg"] + 1) or "(one page so far)"


WINDOW = 200_000  # tokens; an instance's "context_window" overrides it


def _session(inst):
    from daedalus_hookkit import pages as pg
    from .pane import transcript_path
    if not inst.sid:
        return None
    spec = registry.load(inst.name)
    path = transcript_path(spec["cwd"], inst.sid)
    if not path.is_file():
        return None
    cfg = pg.config()
    cfg.update(spec.get("page_config") or {})
    return spec, cfg, pg.update(inst.sid, path, cfg)


def _first_text(ix: dict, turn: dict, n: int) -> str:
    from daedalus_hookkit import pages as pg
    try:
        with open(ix["transcript"], "rb") as f:
            f.seek(int(turn.get("at") or 0))
            ev = json.loads(f.readline())
        text = pg.user_text(ev) if isinstance(ev, dict) else None
    except (OSError, ValueError):
        text = None
    text = (text or "").strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def page_map(inst) -> dict:
    """The context map as data, for the cockpit's tree. One entry per run: handle, span, turn count, token
    share, in the window or paged out. A loud run carries its handle and times and nothing else: no title,
    no turn text, ever."""
    from daedalus_hookkit import pages as pg
    got = _session(inst)
    if not got:
        return {"sid": inst.sid, "runs": []}
    spec, cfg, ix = got
    pairs = pg.flagged_runs(inst.sid, ix, cfg)
    ctx = int(ix.get("last_ctx") or 0)
    window = int(spec.get("context_window") or WINDOW)
    runs = []
    for k, (r, loud) in enumerate(pairs):
        start = r["turns"][0].get("pos")
        nxt = pairs[k + 1][0] if k + 1 < len(pairs) else None
        end = (nxt["turns"][0].get("pos") if nxt and nxt["seg"] == r["seg"]
               else (ctx if r["seg"] == ix["seg"] else None))
        row = {"handle": pg.handle(inst.sid, r), "from": r["from"], "to": r["to"], "turns": len(r["turns"]),
               "in_window": r["seg"] == ix["seg"], "why": r.get("why"),
               "tokens": (end - start) if isinstance(start, int) and isinstance(end, int) and end >= start
               else None, "loud": bool(loud)}
        if not loud:
            row["title"] = _first_text(ix, r["turns"][0], 200)
            row["items"] = [{"i": t["i"], "ts": t.get("ts"), "text": _first_text(ix, t, 300)}
                            for t in r["turns"]]
        runs.append(row)
    first = next((t.get("pos") for t in ix["turns"] if isinstance(t.get("pos"), int)), None)
    usage = (getattr(inst, "context", None) or {}).get("usage") or {}
    return {"sid": inst.sid, "runs": runs, "ctx": usage.get("totalTokens") or ctx,
            "window": usage.get("maxTokens") or window, "base": first,
            "loud": sum(1 for x in runs if x["loud"]), "parts": base_parts(inst, spec, cfg, ix)}


def _preview(path: str, cues: list, n: int = 15) -> tuple[str | None, str | None]:
    """(first n lines, note). Text that matches a loud cue isn't shown at all."""
    from daedalus_hookkit import pages as pg
    try:
        text = Path(os.path.expanduser(path)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, "missing"
    if pg._cue_hit(text, cues):
        return None, "contains loud material: not shown"
    return "\n".join(text.splitlines()[:n]), None


def base_parts(inst, spec: dict, cfg: dict, ix: dict) -> list:
    """What the session carries before the conversation, part by part, each with tokens where the CLI reports
    them. A part nothing reports says "not reported"; nothing is guessed except hook tokens (≈ chars/4)."""
    from daedalus_hookkit import pages as pg
    from . import policy
    cues = cfg.get("loud_cues") or []
    ctx = getattr(inst, "context", None) or {}
    usage, init = ctx.get("usage") or {}, ctx.get("init") or {}
    started = pg.parse_time(ix["turns"][0]["ts"]) if ix.get("turns") else None
    started = started.timestamp() if started else None
    parts: list = []

    def part(group, name, **kw):
        parts.append({"group": group, "name": name, **kw})

    secs = usage.get("systemPromptSections")
    if secs:
        for sec in secs:
            part("system prompt", sec.get("name") or "?", tokens=sec.get("tokens"))
    else:
        part("system prompt", "Claude Code system prompt", status="not reported",
             note=ctx.get("usage_error") or "reported after the instance's next ask")

    if spec.get("persona"):
        f = Path(os.path.expanduser(spec["persona"]))
        f = f if f.is_absolute() else registry.instances_dir() / f
        then = registry.state(inst.name).get("persona_hash")
        status = ("missing ✗" if not f.exists() else
                  "changed since session start ⚠" if then and then != spec.get("persona_hash") else "loaded ✓")
        pv, note = _preview(str(f), cues)
        part("persona", f.name, path=str(f), status=status, hash=spec.get("persona_hash"), preview=pv, note=note)
    else:
        part("persona", "(no persona file)", status="none")

    mem = usage.get("memoryFiles")
    if mem is None:
        part("CLAUDE.md and memory", "files", status="not reported")
    for m in mem or []:
        p = str(m.get("path") or "")
        exists = bool(p) and os.path.exists(os.path.expanduser(p))
        changed = exists and started and os.path.getmtime(os.path.expanduser(p)) > started
        pv, note = _preview(p, cues) if exists else (None, None)
        lines = None
        if exists and Path(p).name == "MEMORY.md":
            lines = sum(1 for _ in open(os.path.expanduser(p), encoding="utf-8", errors="replace"))
        part("CLAUDE.md and memory", Path(p).name or "?", path=p, kind=m.get("type"), tokens=m.get("tokens"),
             lines=lines, preview=pv, note=note,
             status="missing ✗" if not exists else "changed since session start ⚠" if changed else "loaded ✓")

    for name, text in session_start_hooks(ix):
        loud = pg._cue_hit(text, cues)
        part("SessionStart hooks", name, tokens=len(text) // 4, approx=True,
             preview=None if loud else "\n".join(text.splitlines()[:15]),
             note="matches a loud cue: not shown" if loud else None)
    if not any(p["group"] == "SessionStart hooks" for p in parts):
        part("SessionStart hooks", "(none recorded in this session)")

    st = usage.get("systemTools")
    if st is not None:
        part("tools", f"built-in ({len(st)})", tokens=sum(int(t.get("tokens") or 0) for t in st))
    elif init.get("tool_count") is not None:
        part("tools", f"built-in and MCP ({init['tool_count']})", status="tokens not reported")
    else:
        part("tools", "built-in", status="not reported")
    servers: dict = {}
    key = lambda n: re.sub(r"[^a-z0-9]+", "_", str(n or "?").lower())  # init says "claude.ai Gmail", /context "claude_ai_Gmail"
    for t in usage.get("mcpTools") or []:
        s = servers.setdefault(key(t.get("serverName")), {"n": 0, "tokens": 0, "name": t.get("serverName") or "?"})
        s["n"] += 1
        if t.get("isLoaded") is False:  # deferred: only its name is in context until a tool search loads it
            s["deferred"] = s.get("deferred", 0) + int(t.get("tokens") or 0)
        else:
            s["tokens"] += int(t.get("tokens") or 0)
    for s in init.get("mcp_servers") or []:
        row = servers.setdefault(key(s.get("name")), {"n": 0, "tokens": 0})
        row.update(status=s.get("status"), name=s.get("name") or "?")
    for _, s in sorted(servers.items()):
        n = s["name"]
        bad = s.get("status") not in (None, "connected")
        part("tools", f"mcp: {n} ({s['n']})", tokens=s["tokens"] or None,
             note=f"deferred: {s['deferred']} tokens if all loaded" if s.get("deferred") else None,
             status=f"{s['status']} ✗" if bad else s.get("status"), failed=bad)
    for e in init.get("plugin_errors") or []:
        part("tools", f"plugin: {e.get('plugin')}", status=f"failed ✗ ({e.get('type')})", failed=True)

    sk, ag = usage.get("skills"), usage.get("agents")
    part("skills and agents", "skills", tokens=(sk or {}).get("tokens") if isinstance(sk, dict) else None,
         status=None if sk is not None else "not reported")
    part("skills and agents", f"agents ({len(ag)})" if ag is not None else "agents",
         tokens=sum(int(a.get("tokens") or 0) for a in ag or []) or None,
         status=None if ag is not None else "not reported")

    part("policy", policy.preset_name(inst.name), status="info")
    return parts


def session_start_hooks(ix: dict) -> list:
    """[(hook, output)] for the SessionStart hooks recorded in the transcript."""
    out = []
    try:
        with open(ix["transcript"], encoding="utf-8", errors="replace") as f:
            for raw in f:
                if '"SessionStart' not in raw:
                    continue
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                a = ev.get("attachment") if isinstance(ev.get("attachment"), dict) else {}
                if a.get("hookEvent") != "SessionStart":
                    continue
                text = str(a.get("content") or a.get("stdout") or "")
                cmd = str(a.get("command") or a.get("hookName") or "hook")
                out.append((f"{a.get('hookName', 'SessionStart')}: {cmd.split('/')[-1][:60]}", text))
    except OSError:
        pass
    return out


def recall_text(inst, handle: str) -> str:
    """A run's text for loading back into the instance. Never a loud run's."""
    from daedalus_hookkit import pages as pg
    got = _session(inst)
    if not got:
        raise ValueError("no session")
    _, cfg, ix = got
    for r, loud in pg.flagged_runs(inst.sid, ix, cfg):
        if pg.handle(inst.sid, r) == handle:
            if loud:
                raise ValueError("that run is loud: it's loaded only if Kohl raises it, in their own words")
            return pg.recall(ix, handle)
    raise ValueError(f"no run {handle} in this session")


def history(inst, n: int = 6) -> list:
    """The last n exchanges of an instance's session, for a person opening the cockpit. A turn on a loud
    page is never shown, only its handle: the same rule as the page table."""
    from daedalus_hookkit import pages as pg
    from .pane import transcript_path
    if not inst.sid:
        return []
    spec = registry.load(inst.name)
    path = transcript_path(spec["cwd"], inst.sid)
    if not path.is_file():
        return []
    cfg = pg.config()
    cfg.update(spec.get("page_config") or {})
    ix = pg.update(inst.sid, path, cfg)
    loud = {}
    for r, is_loud in pg.flagged_runs(inst.sid, ix, cfg):
        if is_loud:
            for t in r["turns"]:
                loud[t["i"]] = pg.handle(inst.sid, r)
    turns: list = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            text = pg.user_text(ev)
            if text is not None:
                turns.append({"i": len(turns), "user": text, "reply": []})
            elif ev.get("type") == "assistant" and turns and not ev.get("isSidechain"):
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                        turns[-1]["reply"].append(b["text"])
    out = []
    for t in turns[-n:]:
        if t["i"] in loud:
            out.append({"loud": loud[t["i"]]})
        else:
            out.append({"user": t["user"][:2000], "reply": "\n".join(t["reply"])[:4000]})
    return out


def log(name: str, **kw) -> None:
    d = wire.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "pandemoniumd.log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": round(time.time(), 3), "who": name, **kw}) + "\n")


class Instance:
    def __init__(self, sup: "Supervisor", name: str):
        self.sup, self.name = sup, name
        self.proc: asyncio.subprocess.Process | None = None
        self.want = False
        self.restarts = 0
        self.busy: str | None = None
        self.queued = 0
        self.attached: str | None = None
        self.context: dict = {}  # the latest base breakdown from the worker (names, paths, tokens)
        self.sid = registry.state(name).get("sid")
        self.task: asyncio.Task | None = None
        self.asked: dict = {}  # ask id -> its text, until the ask starts (for its turn trace)
        self.tracing: trace.Builder | None = None

    async def start(self) -> None:
        self.want = True
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._keep_alive())

    async def stop(self) -> None:
        self.want = False
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 10)
            except asyncio.TimeoutError:
                self.proc.kill()
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)

    async def _keep_alive(self) -> None:
        fails = 0
        while self.want:
            began = time.time()
            self.proc = await asyncio.create_subprocess_exec(
                *self.sup.worker_cmd(self.name), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=wire.LIMIT, env={**self.sup.worker_env(), "PANDEMONIUM_INSTANCE": self.name})
            log(self.name, op="spawn", pid=self.proc.pid)
            await self._read(self.proc)
            code = await self.proc.wait()
            self._flush_trace()
            self.asked.clear()
            self.sup.fail_open(self.name, f"the instance exited ({code})")
            self.busy, self.queued = None, 0
            if not self.want:
                break
            self.restarts += 1
            fails = 0 if time.time() - began > 300 else fails + 1
            delay = BACKOFF[min(fails, len(BACKOFF) - 1)]
            log(self.name, op="exit", code=code, restart_in=delay)
            await asyncio.sleep(delay)

    async def _read(self, proc) -> None:
        while True:
            line = await proc.stdout.readline()
            if not line:
                return
            ev = wire.loads(line)
            if not ev:
                continue
            ev["name"] = self.name
            kind = ev.get("ev")
            self._trace(ev)
            if kind == "context":
                self.context = ev.get("context") or {}
                continue  # metadata for the map; not logged or broadcast
            if kind == "ready":
                self.sid = ev.get("sid") or self.sid
            elif kind == "started":
                self.busy = ev.get("id")
            elif kind in ("done", "error"):
                self.busy = None
                if ev.get("sid"):
                    self.sid = ev["sid"]
                    registry.save_state(self.name, sid=self.sid,
                                        **({"persona_hash": ev["persona_hash"]} if ev.get("persona_hash") else {}))
            elif kind == "perm":
                self.sup.perm_opened(self.name, ev)
            elif kind == "attached":
                self.attached = ev.get("here")
            log(self.name, op=kind, id=ev.get("id"), tool=ev.get("tool"), decision=ev.get("decision"),
                why=ev.get("why") if kind in ("policy", "perm") else None,
                chars=len(ev.get("reply") or ev.get("text") or "") or None, left=ev.get("left"))
            self.sup.broadcast(ev)

    def _model(self) -> str | None:
        try:
            return registry.load(self.name).get("model")
        except Exception:
            return None

    def _trace(self, ev: dict) -> None:
        """Fold the stream into the current ask's house turn trace (trace.py). Never fails the stream."""
        try:
            kind, b = ev.get("ev"), self.tracing
            if kind == "started":
                self._flush_trace()
                aid = ev.get("id") or "?"
                self.tracing = trace.Builder(self.name, aid, self.asked.pop(aid, None), session=self.sid,
                                             model=self._model())
            elif b is None:
                return
            elif kind in ("text", "tool", "reincarnated"):
                b.feed(ev)
            elif kind in ("done", "error") and ev.get("id") == b.t["turn"]:
                b.end(ev)
                if kind == "error":  # no context follows an error
                    self._flush_trace()
            elif kind == "context" and b.ended:
                self._flush_trace(ev.get("context") or {})
        except Exception as e:
            log(self.name, op="trace_error", error=type(e).__name__)

    def _flush_trace(self, context: dict | None = None) -> None:
        b, self.tracing = self.tracing, None
        if b is None:
            return
        try:
            if not b.ended:
                b.end({"ev": "error", "error": "the instance exited mid-ask"})
            t = b.finish(context)
            trace.save(t)
            self.sup.broadcast({"ev": "trace", "name": self.name, "id": t["turn"], "trace": t})
        except Exception as e:
            log(self.name, op="trace_error", error=type(e).__name__)

    def send(self, msg: dict) -> bool:
        if not self.proc or self.proc.returncode is not None or not self.proc.stdin:
            return False
        self.proc.stdin.write(wire.dumps(msg))
        return True

    def ask(self, text: str, here: str | None = None) -> str | None:
        aid = uuid.uuid4().hex[:12]
        if not self.send({"op": "ask", "id": aid, "text": text, **({"here": here} if here else {})}):
            return None
        self.asked[aid] = text
        self.queued += 1
        return aid

    def info(self) -> dict:
        running = bool(self.proc and self.proc.returncode is None)
        return {"name": self.name, "running": running, "busy": self.busy, "queued": self.queued,
                "attached": self.attached,
                "sid": self.sid, "restarts": self.restarts}


class Supervisor:
    def __init__(self, worker_cmd=None):
        self._worker_cmd = worker_cmd
        self.instances: dict = {}
        self.watchers: set = set()
        self.perms: dict = {}  # pid -> {"name", "tool", "input", "id", "at", "timer"}
        self.waiters: dict = {}  # ask id -> future, for asks the supervisor makes itself (the bus)
        self.links: dict = {}  # name -> bus.Link
        self.held: list = []  # DMs the bus didn't deliver: who, which daemon, why. Never their text.
        self.pickups: dict = {}  # name -> pickup.Pickup, for instances that take approved Plans work
        self.last_active: dict = {}  # name -> when it last did anything (pickup waits for a quiet spell)
        self.residents: dict = {}  # name -> residents.Follow: daemon-core daemons watched, never run, from here


    log = staticmethod(lambda name, **kw: log(name, **kw))

    async def ask_and_wait(self, name: str, text: str, timeout: float, started=None) -> dict | None:
        """Ask an instance and wait for its done/error event; on timeout interrupt it and return None."""
        inst = self.get(name)
        await self.ensure(inst)
        aid = inst.ask(text)
        if not aid:
            return {"ev": "error", "error": f"{name} isn't running"}
        fut = asyncio.get_running_loop().create_future()
        self.waiters[aid] = fut
        if started:
            started(aid)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.waiters.pop(aid, None)
            inst.send({"op": "interrupt"})
            return None

    def kill_pickup(self, name: str | None) -> None:
        """The kill switch stops the item in flight, not just the next one: interrupt it and end its wait."""
        for n, pk in self.pickups.items():
            if (name is None or n == name) and pk.aid:
                inst = self.instances.get(n)
                if inst:
                    inst.send({"op": "interrupt"})
                fut = self.waiters.pop(pk.aid, None)
                if fut and not fut.done():
                    fut.set_result({"ev": "error", "error": "stopped by the kill switch", "killed": True})
                log(n, op="pickup_killed")

    def worker_cmd(self, name: str) -> list:
        return (self._worker_cmd or [sys.executable, "-m", "pandemonium.instance"]) + [name]

    def worker_env(self) -> dict:
        env = dict(os.environ)
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):  # the plan login, never the key
            env.pop(k, None)
        return env

    def get(self, name: str) -> Instance:
        if name in self.residents:
            raise KeyError(f"{name} is a daemon-core resident: watch-only here (its own vessel runs it)")
        if name not in registry.names():
            raise KeyError(f"no instance named {name!r} (add {registry.instances_dir()}/{name}.json)")
        if name not in self.instances:
            self.instances[name] = Instance(self, name)
        return self.instances[name]

    # --- events and permissions ------------------------------------------------------------------

    def worker_of(self, pid: int) -> str | None:
        """The instance whose worker process is `pid` or one of its ancestors, if any."""
        workers = {i.proc.pid: n for n, i in self.instances.items() if i.proc and i.proc.returncode is None}
        seen = 0
        while pid > 1 and seen < 64:
            if pid in workers:
                return workers[pid]
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
                pid = int(stat.rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                return None
            seen += 1
        return None

    def broadcast(self, ev: dict) -> None:
        kind = ev.get("ev")
        if ev.get("name"):
            self.last_active[ev["name"]] = time.time()
        if kind in ("done", "error") and ev.get("name") in self.instances:
            inst = self.instances[ev["name"]]
            inst.queued = max(0, inst.queued - 1)
            fut = self.waiters.pop(ev.get("id"), None)
            if fut and not fut.done():
                fut.set_result(ev)
            if ev.get("all"):
                for aid in [k for k in self.waiters]:
                    f = self.waiters.pop(aid)
                    if not f.done():
                        f.set_result(ev)
        for q in list(self.watchers):
            q.put_nowait(ev)

    def perm_opened(self, name: str, ev: dict) -> None:
        pid = ev["pid"]
        timer = asyncio.get_running_loop().call_later(PERM_TIMEOUT, self.answer, pid, False,
                                                      "Nobody answered in time, so it was denied.")
        self.perms[pid] = {"name": name, "tool": ev.get("tool"), "input": ev.get("input"), "id": ev.get("id"),
                           **({"why": ev["why"]} if ev.get("why") else {}),
                           "at": time.time(), "timer": timer}
        inst = self.instances.get(name)
        if inst and ev.get("id"):
            inst.busy = ev["id"]

    def answer(self, pid: str, allow: bool, why: str | None = None) -> bool:
        p = self.perms.pop(pid, None)
        if not p:
            return False
        p["timer"].cancel()
        inst = self.instances.get(p["name"])
        if inst:
            inst.send({"op": "perm_answer", "pid": pid, "allow": bool(allow), "why": why})
        log(p["name"], op="answer", tool=p["tool"], allow=bool(allow), timed_out=why is not None and not allow)
        self.broadcast({"ev": "answered", "name": p["name"], "pid": pid, "allow": bool(allow)})
        return True

    def fail_open(self, name: str, why: str) -> None:
        """An instance went away: drop its waiting permissions (nothing to answer them) and end its asks."""
        for pid in [k for k, p in self.perms.items() if p["name"] == name]:
            self.perms.pop(pid)["timer"].cancel()
        inst = self.instances.get(name)
        if inst and inst.queued:
            self.broadcast({"ev": "error", "name": name, "id": None, "error": why, "all": True})

    # --- the bus ---------------------------------------------------------------------------------

    async def ensure(self, inst: Instance) -> None:
        await inst.start()
        for _ in range(100):
            if inst.proc and inst.proc.returncode is None:
                break
            await asyncio.sleep(0.05)

    def hold(self, name: str, m: dict, why: str, private: bool = False) -> None:
        """Note a DM the bus didn't deliver. No text, ever: it stays on the server, where its owner reads it.
        A private one (family room, guest room, anything from @cass) keeps only the sender and the room."""
        entry = {"name": name, "sender": m.get("sender"), "why": why, "private": private, "at": time.time()}
        if not private:
            entry["dm"] = m.get("dm")
        self.held.append(entry)
        del self.held[:-200]
        log(name, op="bus_held", sender=m.get("sender"), why=why, **({} if private else {"dm": m.get("dm")}))
        self.broadcast({"ev": "bus_held", **{k: v for k, v in entry.items() if k != "at"}})

    async def bus_deliver(self, link, m: dict) -> None:
        """A DM landed for link.name. Wake the daemon, or hold the DM for a person, and say which."""
        name = link.name
        author = m.get("author") or {}
        local = link.local(author)
        claim = owners.claim_for(link.pol["member"], author, local)
        if owners.private(claim, author, local):
            room = (claim or {}).get("owner") or "private"
            return self.hold(name, m, f"{room} (private: not read by the bus)", private=True)
        if claim and claim["owner"] != owners.PANDEMONIUM:
            up = owners.unit_up(claim.get("unit"))
            return self.hold(name, m, f"owned by {claim['owner']}" + (" (owner is DOWN)" if up is False else ""))
        if bus.is_off(name):
            return self.hold(name, m, "the bus is off for this daemon")
        if not link.allowed(m.get("author") or {}):
            return self.hold(name, m, "the sender isn't on this daemon's allowlist")
        if not link.under_limit():
            return self.hold(name, m, f"over {link.pol['max_per_hour']} wakes this hour")
        text, err = await asyncio.to_thread(link.open, m["dm"], m.get("message") or {})
        if err:
            return self.hold(name, m, f"can't read it ({err})")
        for pat in (claim or {}).get("skip") or []:
            # A claim can leave some messages to another service on the same channel (a queue's /approve,
            # /veto, /retry): not woken on, not held, just left where that service reads them.
            try:
                if re.search(pat, text or ""):
                    log(name, op="bus_skipped", sender=m.get("sender"), dm=m.get("dm"), rule=pat)
                    return None
            except re.error:
                log(name, op="bus_bad_skip", rule=pat)
        m = {**m, "text": text}
        link.recent.append(time.time())
        inst = self.get(name)
        await self.ensure(inst)
        if inst.busy and link.allowed(m.get("author") or {}, "interrupt_from"):
            inst.send({"op": "interrupt"})
        aid = inst.ask(bus.frame(m.get("sender") or "?", m.get("text") or ""))
        if not aid:
            return self.hold(name, m, f"{name} isn't running")
        fut = asyncio.get_running_loop().create_future()
        self.waiters[aid] = fut
        log(name, op="bus_wake", id=aid, dm=m.get("dm"), sender=m.get("sender"), chars=len(m.get("text") or ""))
        self.broadcast({"ev": "bus_wake", "name": name, "id": aid, "sender": m.get("sender"), "dm": m.get("dm"),
                        "queued": inst.queued - 1})
        asyncio.create_task(self._reply(link, m, aid, fut))

    async def _reply(self, link, m: dict, aid: str, fut) -> None:
        ev = await fut
        reply = (ev.get("reply") or "").strip() if ev.get("ev") == "done" else ""
        if not (reply and link.pol.get("reply")):
            return
        try:
            await asyncio.to_thread(link.agent().send, m["dm"], reply, m["partner"])
            log(link.name, op="bus_replied", id=aid, dm=m["dm"], chars=len(reply))
        except Exception as e:
            log(link.name, op="bus_reply_failed", id=aid, dm=m["dm"], error=type(e).__name__)
            self.broadcast({"ev": "bus_reply_failed", "name": link.name, "id": aid, "error": str(e)})

    # --- clients ---------------------------------------------------------------------------------

    async def handle(self, reader, writer) -> None:
        sock = writer.get_extra_info("socket")
        try:
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            peer_pid, uid, _ = struct.unpack("3i", creds)
        except OSError:
            peer_pid, uid = -1, -1
        if uid != os.getuid():
            writer.close()
            return

        def say(obj):
            writer.write(wire.dumps(obj))

        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = wire.loads(line) or {}
                inside = self.worker_of(peer_pid)
                if inside and req.get("op") != "ls":
                    # Nothing expands its own reach: a process an instance started can't answer the queue,
                    # flip the bus, or drive any instance (Unix users per daemon make this a kernel rule).
                    log(inside, op="refused_from_inside", req=req.get("op"))
                    say({"ok": False, "error": "refused: this request comes from inside an instance"})
                    await writer.drain()
                    continue
                try:
                    done = await self.request(req, say, writer)
                except KeyError as e:
                    say({"ok": False, "error": str(e.args[0])})
                    done = False
                except Exception as e:
                    say({"ok": False, "error": f"{type(e).__name__}: {e}"})
                    done = False
                await writer.drain()
                if done:
                    break
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def request(self, req: dict, say, writer) -> bool:
        op = req.get("op")
        if op == "ls":
            out = []
            for n in registry.names():
                out.append(self.instances[n].info() if n in self.instances else
                           {"name": n, "running": False, "busy": None, "queued": 0,
                            "sid": registry.state(n).get("sid"), "restarts": 0})
            for i in out:
                try:
                    i["tier"] = registry.load(i["name"]).get("tier")
                except (OSError, ValueError):
                    i["tier"] = None
                i["held"] = sum(1 for h in self.held if h["name"] == i["name"])
                pk = self.pickups.get(i["name"])
                i["pickup"] = None if not pk else ("off" if pickup.is_off(i["name"]) else
                                                   f"working {pk.current[:8]}" if pk.current else "on")
                link = self.links.get(i["name"])
                acct = link.pol["member"] if link else None
                i["owners_down"] = sorted({c["owner"] for c in owners.claims() if c["account"] == acct
                                           and owners.unit_up(c.get("unit")) is False}) if acct else []
            out += [f.info() for f in self.residents.values()]
            say({"ok": True, "instances": out})
        elif op in ("start", "stop", "restart"):
            inst = self.get(str(req.get("name")))
            if op in ("stop", "restart"):
                await inst.stop()
            if op in ("start", "restart"):
                await inst.start()
            log(inst.name, op=op)
            say({"ok": True, **inst.info()})
        elif op == "ask":
            inst = self.get(str(req.get("name")))
            await self.ensure(inst)
            q: asyncio.Queue = asyncio.Queue()
            self.watchers.add(q)
            try:
                aid = inst.ask(str(req.get("text") or ""), req.get("here"))
                if not aid:
                    say({"ok": False, "error": f"{inst.name} isn't running"})
                    return False
                log(inst.name, op="ask", id=aid, chars=len(str(req.get("text") or "")))
                say({"ok": True, "id": aid, "queued": inst.queued - 1})
                await writer.drain()
                while True:
                    ev = await q.get()
                    if ev.get("name") != inst.name:
                        continue
                    if ev.get("id") == aid or ev.get("all"):
                        say(ev)
                        await writer.drain()
                        if ev.get("ev") in ("done", "error"):
                            return False
            finally:
                self.watchers.discard(q)
        elif op == "interrupt":
            inst = self.get(str(req.get("name")))
            say({"ok": inst.send({"op": "interrupt"})})
        elif op == "renew":
            inst = self.get(str(req.get("name")))
            say({"ok": inst.send({"op": "renew"})})
        elif op == "history":
            inst = self.get(str(req.get("name")))
            say({"ok": True, "turns": await asyncio.to_thread(history, inst, int(req.get("n") or 6))})
        elif op == "map":
            inst = self.get(str(req.get("name")))
            say({"ok": True, **(await asyncio.to_thread(page_map, inst))})
        elif op == "recall":
            inst = self.get(str(req.get("name")))
            h = str(req.get("handle") or "")
            try:
                text = await asyncio.to_thread(recall_text, inst, h)
            except ValueError as e:
                say({"ok": False, "error": str(e)})
                return False
            await self.ensure(inst)
            aid = inst.ask(f"[Pandemonium: Kohl recalled page {h} into your context from the cockpit. Read it; "
                           f"reply only 'loaded {h}'.]\n\n{text}")
            log(inst.name, op="recall", handle=h)
            say({"ok": bool(aid), "id": aid})
        elif op == "loud":
            from daedalus_hookkit import pages as pg
            h = str(req.get("handle") or "")
            try:
                pg.set_loud(h, bool(req.get("loud", True)))
            except ValueError as e:
                say({"ok": False, "error": str(e)})
                return False
            log(str(req.get("name") or "*"), op="mark_loud", handle=h)
            say({"ok": True})
        elif op == "fork_before":
            inst = self.get(str(req.get("name")))
            say({"ok": inst.send({"op": "fork_before", "handle": str(req.get("handle") or "")})})
        elif op == "pages":
            inst = self.get(str(req.get("name")))
            say({"ok": True, "pages": await asyncio.to_thread(page_table, inst)})
        elif op == "turns":
            name, n = str(req.get("name") or ""), max(1, min(int(req.get("n") or 20), 100))
            if name in self.residents:
                try:
                    out = await asyncio.to_thread(turns.resident, self.residents[name].spec, n)
                except Exception as e:
                    say({"ok": False, "error": residents.why_failed(e)})
                    return False
                say({"ok": True, "resident": True, **out})
            else:
                self.get(name)
                say({"ok": True, "turns": await asyncio.to_thread(turns.familiar, name, n)})
        elif op == "perms":
            say({"ok": True, "perms": [{"pid": k, **{x: v for x, v in p.items() if x != "timer"}}
                                       for k, p in self.perms.items()]})
        elif op == "answer":
            say({"ok": self.answer(str(req.get("pid")), bool(req.get("allow")), req.get("why"))})
        elif op == "bus":
            name = req.get("name") or None
            if name:
                self.get(str(name))
            bus.set_off(name, not req.get("on"))
            if not req.get("on"):
                self.kill_pickup(name)
            log(name or "*", op="bus_on" if req.get("on") else "bus_off")
            say({"ok": True, "links": {n: l.connected for n, l in self.links.items()}})
        elif op == "pickup":
            name = str(req.get("name") or "")
            self.get(name)
            pickup.set_off(name, not req.get("on"))
            if not req.get("on"):
                self.kill_pickup(name)
            log(name, op="pickup_on" if req.get("on") else "pickup_off")
            say({"ok": True, "configured": name in self.pickups, "off": pickup.is_off(name)})
        elif op == "held":
            say({"ok": True, "held": self.held[-50:]})
        elif op == "watch":
            q = asyncio.Queue()
            self.watchers.add(q)
            say({"ok": True})
            try:
                while True:
                    say(await q.get())
                    await writer.drain()
            finally:
                self.watchers.discard(q)
        else:
            say({"ok": False, "error": f"unknown op {op!r}"})
        return False

    def follow_residents(self) -> None:
        """Start following each daemon-core resident's live feed (residents.py). A name an instance already has
        is skipped: one name, one daemon."""
        taken = set(registry.names())
        for n in residents.names():
            if n in taken:
                log(n, op="resident_skipped", why="an instance has this name")
                continue
            try:
                self.residents[n] = residents.Follow(self, n, residents.load(n))
                self.residents[n].start()
            except (OSError, ValueError) as e:
                log(n, op="resident_failed", error=str(e))

    async def serve(self, path=None) -> None:
        path = path or wire.socket_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        if path.exists():
            path.unlink()
        old = os.umask(0o177)
        try:
            server = await asyncio.start_unix_server(self.handle, path=str(path), limit=wire.LIMIT)
        finally:
            os.umask(old)
        for n in registry.names():
            try:
                spec = registry.load(n)
                if spec.get("autostart"):
                    await self.get(n).start()
                pol = bus.policy(spec)
                if pol:
                    self.links[n] = bus.Link(n, pol, self.bus_deliver)
                    self.links[n].start()
                pk = pickup.config(spec)
                if pk:
                    self.pickups[n] = pickup.Pickup(self, n, pk)
                    self.pickups[n].start()
            except (OSError, ValueError) as e:
                log(n, op="autostart_failed", error=str(e))
        self.follow_residents()
        log("pandemoniumd", op="up", socket=str(path))
        # Not serve_forever(): on cancel it waits for every client (3.12+), so an open `pan watch` or cockpit
        # would stall a restart until systemd killed us. Wait here, then hang up on the clients first.
        try:
            await asyncio.get_running_loop().create_future()
        finally:
            server.close()
            if hasattr(server, "close_clients"):
                server.close_clients()
            await asyncio.wait_for(server.wait_closed(), 5)


async def run_until_signalled(sup: Supervisor) -> None:
    import signal
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(sup.serve())
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        await asyncio.gather(*(l.stop() for l in sup.links.values()), return_exceptions=True)
        await asyncio.gather(*(p.stop() for p in sup.pickups.values()), return_exceptions=True)
        await asyncio.gather(*(r.stop() for r in sup.residents.values()), return_exceptions=True)
        await asyncio.gather(*(i.stop() for i in sup.instances.values()), return_exceptions=True)
        log("pandemoniumd", op="down")


def main() -> None:
    asyncio.run(run_until_signalled(Supervisor()))


if __name__ == "__main__":
    main()
