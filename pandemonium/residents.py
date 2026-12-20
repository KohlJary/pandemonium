"""Residents: daemon-core daemons the cockpit watches beside its familiars (Plans "Show the work", 55073edc).

A familiar is a Claude Code session pandemoniumd runs. A resident is a daemon its own vessel runs; pandemoniumd
only follows what the vessel says about it. One file per resident at ~/.config/pandemonium/residents/NAME.json:

  {"url": "http://127.0.0.1:8000",   the daemon's vessel
   "token_file": "wren.token",       its record token: relative to the residents dir, or absolute. Refused
                                     unless only its owner can read it (mode 0600 or tighter).
   "viewer": "operator"}             who the cockpit is showing it to: operator (default) or auditor:<name>.
                                     The daemon's own rules (its TRACE_ACCESS file, or its panel answer) decide
                                     what that reader gets; the vessel shapes every event before it leaves.

pandemoniumd long-polls the vessel's GET /record/traces/live and broadcasts each event under the resident's
name, in the cockpit's own words (started, text, tool, tool_result, done, trace), with "resident": true.
Watch-only: nobody asks a resident anything, starts or stops it, or answers for it from here.

Nothing is stored here: the vessel's session log is the record. The token is read per request (so a rotated
token is picked up), never logged and never sent to a client. Following starts from now: events the vessel
held from before pandemoniumd connected aren't replayed into the cockpit.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import registry, wire

BACKOFF = (1, 2, 5, 15, 60)
WAIT = 20  # seconds the vessel holds a long poll open
CLOSED_RECHECK = 30  # seconds between polls while the daemon's traces aren't open to this reader


def residents_dir() -> Path:
    return wire.config_dir() / "residents"


def names() -> list:
    d = residents_dir()
    return sorted(p.stem for p in d.glob("*.json") if registry.NAME.fullmatch(p.stem)) if d.is_dir() else []


def load(name: str) -> dict:
    if not registry.NAME.fullmatch(name or ""):
        raise ValueError(f"bad resident name: {name!r}")
    spec = json.loads((residents_dir() / f"{name}.json").read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or not spec.get("url") or not spec.get("token_file"):
        raise ValueError(f"{name}: a resident needs a url and a token_file")
    url = urllib.parse.urlparse(str(spec["url"]))
    if url.scheme not in ("http", "https") or not url.netloc:
        raise ValueError(f"{name}: url must be http(s)://host[:port]")
    viewer = str(spec.get("viewer") or "operator").strip().lower()
    if viewer != "operator" and not (viewer.startswith("auditor:") and len(viewer) > 8 and "*" not in viewer):
        raise ValueError(f"{name}: viewer is operator or auditor:<name>")
    p = Path(os.path.expanduser(str(spec["token_file"])))
    return {"url": str(spec["url"]).rstrip("/"), "token_file": p if p.is_absolute() else residents_dir() / p,
            "viewer": viewer}


def token(path: Path) -> str:
    """The record token, only from a file nobody but its owner can read."""
    st = os.stat(path)
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PermissionError(f"{path.name} is readable by others; chmod 600 it")
    t = path.read_text(encoding="utf-8").strip()
    if not t:
        raise ValueError(f"{path.name} is empty")
    return t


def fetch(spec: dict, after: int, wait: float) -> dict:
    """One long poll. Raises on anything but a 200 with a JSON object."""
    q = urllib.parse.urlencode({"after": after, "wait": wait, "viewer": spec["viewer"]})
    req = urllib.request.Request(f"{spec['url']}/record/traces/live?{q}",
                                 headers={"Authorization": f"Bearer {token(spec['token_file'])}"})
    with urllib.request.urlopen(req, timeout=wait + 15) as r:
        out = json.loads(r.read())
    if not isinstance(out, dict):
        raise ValueError("the vessel's answer wasn't an object")
    return out


def why_failed(e: Exception) -> str:
    """A reason the cockpit can show, never the token or a response body."""
    if isinstance(e, urllib.error.HTTPError):
        return {401: "the vessel refused the record token (401)"}.get(e.code, f"the vessel answered {e.code}")
    if isinstance(e, urllib.error.URLError):
        return f"can't reach the vessel ({type(e.reason).__name__})"
    if isinstance(e, (PermissionError, FileNotFoundError, ValueError)):
        return str(e) if not isinstance(e, FileNotFoundError) else "the token file is missing"
    return type(e).__name__


class Follow:
    """Follows one resident's live feed for the supervisor. `sup` needs broadcast(ev) and log(name, **kw)."""

    def __init__(self, sup, name: str, spec: dict, fetcher=fetch, sleep=asyncio.sleep):
        self.sup, self.name, self.spec = sup, name, spec
        self._fetch, self._sleep = fetcher, sleep
        self.task: asyncio.Task | None = None
        self.connected = False
        self.open: bool | None = None  # are its traces open to this reader; None until the first answer
        self.why: str | None = None  # why it isn't connected, or isn't open
        self.busy: str | None = None  # the session in progress, if one is
        self.head: int | None = None  # None: not caught up to now yet

    def info(self) -> dict:
        return {"name": self.name, "resident": True, "running": self.connected, "busy": self.busy, "queued": 0,
                "sid": None, "restarts": 0, "open": self.open, "why": self.why, "viewer": self.spec["viewer"],
                "tier": "daemon"}

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None

    def _state(self, connected: bool, open_: bool | None, why: str | None) -> None:
        if (connected, open_, why) != (self.connected, self.open, self.why):
            self.connected, self.open, self.why = connected, open_, why
            self.sup.log(self.name, op="resident", connected=connected, open=open_)
            self.sup.broadcast({"ev": "resident", "name": self.name, "resident": True, "connected": connected,
                                "open": open_, "why": why})

    async def _run(self) -> None:
        fails = 0
        while True:
            try:
                catching_up = self.head is None
                out = await asyncio.to_thread(self._fetch, self.spec, self.head or 0, 0 if catching_up else WAIT)
                fails = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._state(False, self.open, why_failed(e))
                self.busy = None
                await self._sleep(BACKOFF[min(fails, len(BACKOFF) - 1)])
                fails += 1
                continue
            if out.get("note"):  # the daemon hasn't opened its traces to this reader
                self._state(True, False, str(out["note"]))
                self.busy, self.head = None, None
                await self._sleep(CLOSED_RECHECK)
                continue
            self._state(True, True, None)
            head = int(out.get("head") or 0)
            if catching_up:  # from now on; what it held before isn't replayed
                self.head = head
                continue
            if head < self.head:  # the vessel restarted and its ring began again
                self.busy = None
            self.head = head
            for ev in out.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                ev = {**ev, "name": self.name, "resident": True}
                kind = ev.get("ev")
                if kind == "started":
                    self.busy = str(ev.get("id") or "?")
                elif kind == "done" and ev.get("id") == self.busy:
                    self.busy = None
                self.sup.broadcast(ev)


def shown(v) -> str:
    """A value from a resident's event as the cockpit shows it: withheld parts say how big and why."""
    if isinstance(v, dict) and "hash" in v and "chars" in v:
        why = v.get("redacted") or "withheld at this reader's level"
        return f"[withheld: {v['chars']} chars · {why}]"
    if v is None:
        return ""
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def line(ev: dict) -> str | None:
    """One resident event as a stream line, or None for events the stream doesn't show."""
    kind = ev.get("ev")
    if kind == "started":
        what = ev.get("session_type") or ev.get("kind") or "session"
        why = f" ({ev['trigger']})" if ev.get("trigger") else ""
        return f"▶ {what} began{why} · {ev.get('id')}"
    if kind == "text":
        return ev.get("text") or (shown(ev.get("text_digest")) if ev.get("text_digest") else None)
    if kind == "tool":
        return f"· {ev.get('tool')} {shown(ev.get('input'))[:400]}"
    if kind == "tool_result":
        return f"  ↳ {shown(ev.get('result'))[:400]}"
    if kind == "done":
        reply = ev.get("reply") or (shown(ev.get("reply_digest")) if ev.get("reply_digest") else "")
        status = f"[{ev['status']}] " if ev.get("status") else ""
        return f"■ ended {status}{reply}".rstrip()
    if kind == "resident":
        if not ev.get("connected"):
            return f"! not following: {ev.get('why')}"
        if ev.get("open") is False:
            return f"(its traces aren't open to this reader: {ev.get('why')})"
        return "(following its sessions as they happen)"
    return None

