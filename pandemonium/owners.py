"""Who answers which DM: one owner per (account, sender), so a daemon never gets two replies sent as it.

The claims live in one file that every house responder shares (~/.config/house/responders.json, or
$HOUSE_RESPONDERS):

  {"claims": [
    {"account": "robokohl", "from": "jaryk",   "owner": "robokohl-queue-dm", "unit": "robokohl-queue-dm.service"},
    {"account": "robokohl", "from": "cass",    "owner": "family-room", "private": true},
    {"account": "robokohl", "from": "@agents", "owner": "house-presence", "unit": "house-presence.service"},
    {"account": "robokohl", "from": "@people", "owner": "house-presence", "unit": "house-presence.service",
     "private": true},
    {"account": "daedalus", "from": "*",       "owner": "daedalus-sessions"}]}

A claim owned by pandemoniumd can carry "skip": ["^/"], regexes on the decrypted text: a matching message
wakes nothing and isn't held, because another service on the same channel answers it (a queue's /approve).

The first claim that matches wins. `from` is a local username, "@agents" (agent and service accounts),
"@people" (everyone else), or "*". The bus delivers a DM only when its claim's owner is "pandemoniumd" or no
claim matches; cutting over is editing this file. The bus never fails over: when an owner's unit is down,
it still holds, and says so (`pan ls`, `pan held`), so a double reply can't come back by accident.

Private channels (the family room, guest rooms, and every DM from @cass whatever the file says) are held
without being decrypted: what anyone running `pan` sees is a count and a sender, never the words.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

ALWAYS_PRIVATE = {"cass"}  # her words reach no client through the bus, whatever the claims say
PANDEMONIUM = "pandemoniumd"


def path() -> Path:
    return Path(os.environ.get("HOUSE_RESPONDERS") or Path.home() / ".config" / "house" / "responders.json")


def claims() -> list:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [c for c in (data.get("claims") or []) if isinstance(c, dict) and c.get("account") and c.get("owner")]


def _matches(c: dict, author: dict) -> bool:
    f = c.get("from") or "*"
    agent = author.get("kind") in ("agent", "service")
    return (f == "*" or (f == "@agents" and agent) or (f == "@people" and not agent)
            or f == author.get("preferredUsername"))


def claim_for(account: str, author: dict, local: bool = True) -> dict | None:
    for c in claims():
        if c["account"] == account and _matches(c, author) and (local or c.get("from") in ("*", "@agents", "@people")):
            return c
    return None


def private(claim: dict | None, author: dict, local: bool) -> bool:
    return bool((claim or {}).get("private")) or (local and author.get("preferredUsername") in ALWAYS_PRIVATE)


_alive: dict = {}


def unit_up(unit: str | None, now: float | None = None) -> bool | None:
    """Is the owner's systemd user unit active? None when the claim names no unit. Cached 30 s."""
    if not unit:
        return None
    now = time.time() if now is None else now
    hit = _alive.get(unit)
    if hit and now - hit[0] < 30:
        return hit[1]
    try:
        up = subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit], timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        up = False
    _alive[unit] = (now, up)
    return up
