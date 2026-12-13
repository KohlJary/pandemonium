"""The bus: Babelr DMs reach a daemon the moment they land, by WebSocket event, never by polling.

One link per instance whose file has a "babelr" block:

  "babelr": {"member": "daedalus",        whose token and key (~/.config/MEMBER/babelr.token, babelr-key.pem)
             "from": ["jaryk"],           who may wake it (local usernames; default: just the owner, jaryk)
             "interrupt_from": [],        whose DM may interrupt a busy turn (default: nobody)
             "reply": true,               post the daemon's reply back into the DM (default true)
             "max_per_hour": 20}          wakes per hour; past that, DMs are held for a person (default 20)

Before anything is decrypted, the supervisor checks who owns the DM (owners.py, the shared responders file),
whether it's private (the family room, guest rooms, anything from @cass), the kill switch, the allowlist and
the rate limit. A held DM is never decrypted, and no client ever sees its text. The supervisor holds the keys
and decrypts a DM it delivers straight from the event (ECDH P-256 + AES-GCM, the
babelr_agent client). On a failed tag it refetches the partner's key once, which is the usual drift.

The rules from the autonomy spec, applied because a DM makes a daemon act without a person at a terminal:
- Only allowlisted local senders wake it. A remote account with the same username doesn't count. Anyone
  else's DM is held and shown to clients, not delivered.
- A rate limit per instance, and a kill switch: `pan bus off [NAME]` holds every DM until `pan bus on`.
- Tool calls still go to the permission queue and wait for a person, like any other ask.
- The log keeps who, which DM, and sizes. Never the text.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

from . import registry, wire

BASE = os.environ.get("BABELR_URL", "http://localhost:3000")
HEARTBEAT = 120
DEFAULTS = {"from": ["jaryk"], "interrupt_from": [], "reply": True, "max_per_hour": 20}


def policy(spec: dict) -> dict | None:
    b = spec.get("babelr")
    if not isinstance(b, dict) or not b.get("member"):
        return None
    out = dict(DEFAULTS)
    out.update({k: v for k, v in b.items() if k in DEFAULTS or k == "member"})
    return out


def frame(sender: str, text: str) -> str:
    return (f"[Babelr DM from @{sender}, delivered by Pandemonium. Your reply text is posted back to that DM "
            f"as you.]\n\n{text}")


def off_path() -> Path:
    return wire.state_dir() / "bus-off.json"


def is_off(name: str) -> bool:
    try:
        off = json.loads(off_path().read_text())
    except (OSError, ValueError):
        return False
    return bool(off.get("*") or off.get(name))


def set_off(name: str | None, off: bool) -> None:
    try:
        cur = json.loads(off_path().read_text())
    except (OSError, ValueError):
        cur = {}
    cur[name or "*"] = off
    off_path().parent.mkdir(parents=True, exist_ok=True)
    off_path().write_text(json.dumps(cur))


class Link:
    """One daemon's subscription. `deliver(link, msg)` is the supervisor's callback."""

    def __init__(self, name: str, pol: dict, deliver, agent=None, connect=None):
        self.name, self.pol, self.deliver = name, pol, deliver
        self._agent = agent
        self._injected = agent is not None
        self._connect = connect
        self.me: dict | None = None
        self.dms: dict = {}  # dm id -> partner id
        self.recent: deque = deque()
        self.seen = registry.state(name).get("bus_seen") or {}
        self.task: asyncio.Task | None = None
        self.connected = False

    # --- identity ------------------------------------------------------------------------------

    def agent(self):
        if self._agent is None:
            from babelr_agent import Agent
            conf = Path.home() / ".config" / self.pol["member"]
            key = conf / "babelr-key.pem"
            if not key.exists():  # never mint a new key here: that's the drift that breaks DMs
                raise RuntimeError(f"no Babelr key for @{self.pol['member']} at {key}")
            self._agent = Agent(BASE, (conf / "babelr.token").read_text().strip(), key)
        return self._agent

    def local(self, author: dict) -> bool:
        mine = urlparse((self.me or {}).get("uri") or "").netloc
        theirs = urlparse(author.get("uri") or "").netloc
        return bool(mine) and mine == theirs

    def allowed(self, author: dict, key: str = "from") -> bool:
        return self.local(author) and author.get("preferredUsername") in (self.pol.get(key) or [])

    def under_limit(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        while self.recent and now - self.recent[0] > 3600:
            self.recent.popleft()
        return len(self.recent) < int(self.pol.get("max_per_hour") or 0)

    def mark(self, dm_id: str, published: str) -> None:
        if published > self.seen.get(dm_id, ""):
            self.seen[dm_id] = published
            registry.save_state(self.name, bus_seen=self.seen)

    # --- messages ------------------------------------------------------------------------------

    def open(self, dm_id: str, message: dict) -> tuple:
        """(text, error) for an encrypted DM message, refetching the partner's key once on a bad tag."""
        props = message.get("properties") or {}
        if not (props.get("encrypted") and props.get("iv")):
            return None, "plaintext"
        a = self.agent()
        partner = self.dms.get(dm_id)
        text, err = a._open(message["content"], props["iv"], a._key_for(partner))
        if err == "undecryptable":
            text, err = a._open(message["content"], props["iv"], a._key_for(partner, refresh=True))
        return text, err

    async def on_message(self, message: dict, author: dict) -> None:
        dm_id = message.get("channelId")
        if dm_id not in self.dms or author.get("id") == (self.me or {}).get("id"):
            return
        if message.get("published", "") <= self.seen.get(dm_id, ""):
            return
        self.mark(dm_id, message.get("published", ""))
        # Not decrypted here: the supervisor decides first (owner, privacy, kill switch, allowlist, limit) and
        # decrypts only a DM it is about to deliver.
        await self.deliver(self, {"dm": dm_id, "partner": self.dms[dm_id], "sender": author.get("preferredUsername"),
                                  "author": author, "message": message, "id": message.get("id")})

    async def sync(self, ws) -> None:
        """After every connect: subscribe to every DM, then catch up on what landed while away."""
        a = self.agent()
        self.me = await asyncio.to_thread(a.me)
        if await asyncio.to_thread(a.ensure_key):  # a drifted published key makes every DM to us unreadable
            from .daemon import log
            log(self.name, op="bus_key_republished")
        dms = await asyncio.to_thread(a.dms)
        first_run = not self.seen
        for dm in dms:
            others = [p for p in dm.get("participants") or [] if p.get("id") != self.me["id"]]
            if len(others) != 1:
                continue
            self.dms[dm["id"]] = others[0]["id"]
            await ws.send(json.dumps({"type": "channel:subscribe", "payload": {"channelId": dm["id"]}}))
            last = dm.get("lastMessage") or {}
            if first_run:  # don't replay history the first time a daemon joins the bus
                if last.get("published"):
                    self.mark(dm["id"], last["published"])
                continue
            if last.get("authorId") != self.me["id"] and last.get("published", "") > self.seen.get(dm["id"], ""):
                msgs = await asyncio.to_thread(a._req, "GET", f"/dms/{dm['id']}/messages")
                for m in sorted(msgs.get("messages") or [], key=lambda x: x["message"].get("published", "")):
                    await self.on_message(m["message"], m["author"])

    async def handle(self, ws, raw) -> None:
        ev = wire.loads(raw.encode() if isinstance(raw, str) else raw) or {}
        kind, p = ev.get("type"), ev.get("payload") or {}
        if kind == "connected":
            await self.sync(ws)
        elif kind == "message:new":
            await self.on_message(p.get("message") or {}, p.get("author") or {})
        elif kind in ("conversation:new", "dm:request"):
            conv = p.get("conversation") or {}
            others = [x for x in conv.get("participants") or [] if x.get("id") != (self.me or {}).get("id")]
            if conv.get("id") and len(others) == 1:
                self.dms[conv["id"]] = others[0]["id"]
                await ws.send(json.dumps({"type": "channel:subscribe", "payload": {"channelId": conv["id"]}}))

    # --- the connection ------------------------------------------------------------------------

    async def run(self) -> None:
        import websockets
        url = BASE.replace("http", "ws", 1).rstrip("/") + "/ws"
        delay = 1
        while True:
            try:
                connect = self._connect or (lambda: websockets.connect(
                    url, additional_headers={"Authorization": f"Bearer {self.agent().token}"},
                    max_size=wire.LIMIT, ping_interval=30))
                async with connect() as ws:
                    self.connected, delay = True, 1
                    beat = asyncio.create_task(self._beat(ws))
                    try:
                        async for raw in ws:
                            await self.handle(ws, raw)
                    finally:
                        beat.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # a dropped link reconnects; subscriptions are rebuilt on "connected"
                from .daemon import log
                log(self.name, op="bus_error", error=type(e).__name__)
                if not self._injected:  # a rotated token is picked up on the next try
                    self._agent = None
            self.connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _beat(self, ws) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT)
            await ws.send(json.dumps({"type": "presence:heartbeat", "payload": {}}))

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
