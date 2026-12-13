"""Pickup: an idle instance takes approved Plans work it owns, one item at a time.

The engine's step 4 (robokohl docs/pandemonium.md, "The engine"): Kohl's approval of a phase is the go, so an
approved build item is authorized work and nobody re-asks. An instance with

  "pickup": {"plans": true}                     in its instance file (optional: "member", "max_per_hour",
                                                "idle_for", "poll", "max_minutes")

polls Plans for build items in approved phases, owned by its member, still open, whose "after" items are done.
It takes one, marks it in progress with a note, asks itself with the plan's goal, the phase's goal and the item,
and puts the reply on the item as a comment. A last line "DONE: what shipped" closes the item with that as the
resolution; anything else leaves it in progress with the note, for Kohl to see in the morning, and it's never
picked up again on its own.

Guardrails, from the autonomy spec ("every unattended loop has a rate limit, a kill switch Kohl holds, and logs
Kohl reads"):
- at most max_per_hour items an hour (3), only when the instance has been idle idle_for seconds (120) with
  nothing queued and no permission waiting, and an item gets max_minutes (60) before it's interrupted;
- `pan pickup NAME off` stops it, and so does `pan bus NAME off`; turning it on comes from a person, never from
  inside an instance;
- only kind "build": outreach is never picked up (one approval, one send), and nor is anything else;
- logs are metadata: item ids, lengths, outcomes. Titles and bodies stay in Plans;
- the kill switch also stops the item in flight: it's interrupted and noted "stopped by the kill switch";
- the hour's count is kept on disk, so a restart doesn't reset it.

What reaches the prompt is only what Kohl's approval covers. Plans voids an approval when an item's kind, title,
body, phase or the phase goal changes, so those go in. An item's `why` can change without voiding it, so it is
left out. Owner, rank and "after" can change too without voiding: they decide which approved work gets done and
in what order, not what the work is.

An instance with a "private" list can't have pickup yet: its reply goes onto Plans, which the whole house (and
guests, in rooms that show it) can read, and there's no loud-cue or private-path filter on that reply yet.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from pathlib import Path

from . import bus, registry, wire

BASE = "/plugins/plans"
DEFAULTS = {"max_per_hour": 3, "idle_for": 120, "poll": 300, "max_minutes": 60}
OUTCOME = re.compile(r"^\s*\**(DONE|BLOCKED)\**\s*:\s*(.+)$", re.I)


def config(spec: dict) -> dict | None:
    p = spec.get("pickup")
    if not isinstance(p, dict) or not p.get("plans"):
        return None
    member = p.get("member") or (spec.get("babelr") or {}).get("member")
    if not member or spec.get("private"):  # no filter on what its reply puts into Plans yet
        return None
    return {**DEFAULTS, **{k: p[k] for k in DEFAULTS if k in p}, "member": member}


# --- the kill switch -------------------------------------------------------------------------------

def off_path() -> Path:
    return wire.state_dir() / "pickup-off.json"


def _off() -> list:
    try:
        return json.loads(off_path().read_text())
    except (OSError, ValueError):
        return []


def _recent_path(name: str) -> Path:
    return wire.state_dir() / f"pickup-{name}-recent.json"


def is_off(name: str) -> bool:
    return name in _off() or "*" in _off() or bus.is_off(name)


def set_off(name: str, off: bool) -> None:
    names = set(_off())
    names = names | {name} if off else names - {name}
    off_path().parent.mkdir(parents=True, exist_ok=True)
    off_path().write_text(json.dumps(sorted(names)))


# --- what's eligible -------------------------------------------------------------------------------

def eligible(plans: list, member: str) -> list:
    """[(plan, phase, item)] that this member may pick up now, in plan order."""
    member = member.lower()
    out = []
    for d in plans:
        if d.get("status") in ("done", "archived"):
            continue
        status = {i["id"]: i.get("status") for i in d.get("items") or []}
        for f in sorted(d.get("phases") or [], key=lambda f: f.get("position", 0)):
            if f.get("status") != "approved":
                continue
            items = [i for i in d.get("items") or [] if i.get("phaseId") == f["id"]]
            for i in sorted(items, key=lambda i: (i.get("rank") is None, i.get("rank") or 0, i.get("position", 0))):
                if (i.get("kind") == "build" and i.get("status") == "open"
                        and str(i.get("owner") or "").lower() == member
                        and all(status.get(a) in ("done", "declined") for a in i.get("after") or [])):
                    out.append((d, f, i))
    return out


def prompt(plan: dict, phase: dict, item: dict) -> str:
    parts = [
        "[Pandemonium pickup: approved work from Plans, taken while nobody is at the keyboard]",
        f"Plan: {plan.get('title')}",
        f"Plan goal: {plan.get('goal') or '(none written)'}",
        f"Phase {phase.get('position', 0) + 1}: {phase.get('title')}",
        f"Phase goal (what done looks like): {phase.get('goal') or '(none written)'}",
        f"Item {item['id'][:8]}: {item.get('title')}",
    ]
    parts.append(f"\n{item.get('body') or '(no details)'}\n")
    parts.append(
        "Kohl approved this phase, so the work is authorized: build it the way you would in a session, under "
        "your usual rules (CLAUDE.md and memory), committing and pushing as they say. Nobody is watching live. "
        "Anything outward-facing, anything of Cass's, or anything your policy would ask a person about: don't "
        "do it, say it's what's blocking. Then end your reply with one last line, either\n"
        "DONE: what shipped (commit hashes, where it lives)\n"
        "or\n"
        "BLOCKED: what's in the way and what would unblock it.\n"
        "DONE only when the item and the phase goal's part of it are really met; a partial build is BLOCKED.")
    return "\n".join(parts)


def outcome(reply: str) -> tuple[str, str]:
    """("done" | "blocked", text) from the reply's last DONE:/BLOCKED: line; no such line is blocked."""
    for line in reversed((reply or "").strip().splitlines()):
        m = OUTCOME.match(line)
        if m:
            return m.group(1).lower(), m.group(2).strip()
    return "blocked", "the reply didn't end with DONE: or BLOCKED:, so it stays in progress for a person to read"


# --- the loop --------------------------------------------------------------------------------------

class Pickup:
    def __init__(self, sup, name: str, cfg: dict, agent=None):
        self.sup, self.name, self.cfg = sup, name, cfg
        self._agent = agent
        try:
            self.recent: deque = deque(json.loads(_recent_path(name).read_text()))
        except (OSError, ValueError):
            self.recent = deque()
        self.aid: str | None = None  # the ask in flight, so the kill switch can stop it
        self.task: asyncio.Task | None = None
        self.current: str | None = None  # the item id being worked

    def agent(self):
        if self._agent is None:
            self._agent = bus.Link(self.name, {"member": self.cfg["member"]}, None).agent()
        return self._agent

    def _req(self, method, path, body=None):
        return self.agent()._req(method, path, body) if body is not None else self.agent()._req(method, path)

    def under_limit(self, now: float | None = None) -> bool:
        now = now or time.time()
        while self.recent and now - self.recent[0] > 3600:
            self.recent.popleft()
        return len(self.recent) < int(self.cfg["max_per_hour"])

    def idle(self, now: float | None = None) -> bool:
        now = now or time.time()
        inst = self.sup.instances.get(self.name)
        if inst and (inst.busy or inst.queued):
            return False
        if any(p["name"] == self.name for p in self.sup.perms.values()):
            return False
        return now - self.sup.last_active.get(self.name, 0) >= int(self.cfg["idle_for"])

    def fetch(self) -> list:
        plans = []
        for p in self._req("GET", f"{BASE}/plans") or []:
            if p.get("status") not in ("done", "archived"):
                plans.append(self._req("GET", f"{BASE}/plans/{p['slug']}"))
        return eligible(plans, self.cfg["member"])

    def comment(self, plan: dict, item: dict, body: str) -> None:
        self._req("POST", f"{BASE}/plans/{plan['slug']}/comments", {"body": body, "itemId": item["id"]})

    async def tick(self) -> str:
        """One look. Returns what happened, for the log and the tests."""
        if is_off(self.name):
            return "off"
        if not self.idle() or not self.under_limit():
            return "waiting"
        try:
            work = await asyncio.to_thread(self.fetch)
        except Exception as e:  # Babelr down or a token problem: try again next poll
            self.sup.log(self.name, op="pickup_error", error=type(e).__name__)
            return "error"
        if not work:
            return "nothing"
        plan, phase, item = work[0]
        self.recent.append(time.time())  # counted before anything can fail, so a failing start can't spin
        _recent_path(self.name).parent.mkdir(parents=True, exist_ok=True)
        _recent_path(self.name).write_text(json.dumps(list(self.recent)))
        await asyncio.to_thread(self._req, "POST", f"{BASE}/items/{item['id']}/status", {"status": "in_progress"})
        try:
            await asyncio.to_thread(self.comment, plan, item,
                                    f"Picked up by @{self.cfg['member']}'s Pandemonium instance ({self.name}), "
                                    "unattended. Its reply lands here as a comment.")
        except Exception as e:  # in progress with no note would never be retaken or explained
            try:
                await asyncio.to_thread(self.comment, plan, item,
                                        f"Blocked (left in progress): pickup failed to start ({type(e).__name__})")
            except Exception:
                pass
            self.sup.log(self.name, op="pickup_start_failed", item=item["id"][:8], error=type(e).__name__)
            return "error"
        self.current = item["id"]
        self.sup.log(self.name, op="pickup_start", item=item["id"][:8], left=len(work) - 1)
        self.sup.broadcast({"ev": "pickup", "name": self.name, "item": item["id"][:8], "state": "started"})
        try:
            ev = await self.sup.ask_and_wait(self.name, prompt(plan, phase, item), 60 * int(self.cfg["max_minutes"]),
                                             started=lambda aid: setattr(self, "aid", aid))
        finally:
            self.current, self.aid = None, None
        reply = (ev or {}).get("reply") or ""
        if ev is None:
            state, text = "blocked", f"no reply within {self.cfg['max_minutes']} minutes, so it was interrupted"
        elif ev.get("killed"):
            state, text = "blocked", "stopped by the kill switch"
        elif ev.get("ev") != "done":
            state, text = "blocked", f"the ask failed: {ev.get('error') or ev.get('ev')}"
        else:
            state, text = outcome(reply)
        if reply:
            await asyncio.to_thread(self.comment, plan, item, reply[-12000:])
        if state == "done":
            await asyncio.to_thread(self._req, "POST", f"{BASE}/items/{item['id']}/status",
                                    {"status": "done", "resolution": text})
            await asyncio.to_thread(self.close_phase_if_finished, plan["slug"], item.get("phaseId"))
        else:
            await asyncio.to_thread(self.comment, plan, item, f"Blocked (left in progress): {text}")
        self.sup.log(self.name, op="pickup_" + state, item=item["id"][:8], chars=len(reply))
        self.sup.broadcast({"ev": "pickup", "name": self.name, "item": item["id"][:8], "state": state})
        return state

    def close_phase_if_finished(self, slug: str, phase_id: str | None) -> None:
        """Plans never closes a phase itself; same rule as Chapter-House's plans-work."""
        if not phase_id:
            return
        plan = self._req("GET", f"{BASE}/plans/{slug}") or {}
        phase = next((f for f in plan.get("phases") or [] if f.get("id") == phase_id), None)
        items = [i for i in plan.get("items") or [] if i.get("phaseId") == phase_id]
        if phase and phase.get("status") == "approved" and items and all(
                i.get("status") in ("done", "declined") for i in items):
            self._req("POST", f"{BASE}/phases/{phase_id}/done",
                      {"resolution": "Every item in this phase is done (see each item's resolution)."})

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let one bad item stop the loop; it's logged and skipped next time
                self.sup.log(self.name, op="pickup_error", error=type(e).__name__)
            await asyncio.sleep(int(self.cfg["poll"]))

    def start(self) -> None:
        self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
