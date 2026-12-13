"""Eviction by reincarnation: the one trick of Pandemonium v0.

The SDK can't delete a turn from a live session, but it can resume a session truncated at an earlier
message and fork it to a new id. So when a loud run (Daedalus edict 0015's loud pages) sits near the live
turn while the user has moved on, the pane forks the session at the last entry before the loud run, and
re-seeds what happened after it: the user's words and the replies, verbatim, with any loud run as a
handle only. No model writes a summary here, so nothing re-reads the loud material on the way out.

Pure functions over a transcript and Daedalus's page index; the pane (pane.py) does the SDK calls.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from daedalus_hookkit import pages as pg

SEED_CAP = 12000  # characters of verbatim recap; the oldest turns after the fork go first


def loud_in_tail(sid: str, ix: dict, prompt: str, cfg: dict, now: float | None = None) -> list:
    """Loud runs in the live segment with a turn inside the hot tail, while the prompt starts a different
    run (the same test as the page flag, without marking anything). [(run, loud)] pairs, oldest first."""
    used = ix.get("last_ctx")
    if used is None:
        return []
    floor = used - cfg["hot_tail_tokens"]
    pairs = pg.flagged_runs(sid, ix, cfg, seg=ix["seg"])
    if not pairs:
        return []
    last = pairs[-1][0]
    at = datetime.fromtimestamp(now, timezone.utc) if now is not None else datetime.now(timezone.utc)
    nxt = {"ts": at.isoformat(), "seg": ix["seg"], "words": pg.words(prompt),
           "pivot": pg.pivot(prompt, cfg["pivot_markers"])}
    rw = set().union(*[set(t.get("words") or []) for t in last["turns"][-3:]])
    current = None if pg._breaks(last["turns"][-1], nxt, rw, len(last["turns"]), cfg) else last
    return [(r, loud) for r, loud in pairs
            if loud and r is not current
            and any(t.get("pos") is not None and t["pos"] >= floor for t in r["turns"])]


def _entries(path: str) -> list:
    """(line number, entry) for every parseable transcript line."""
    out = []
    with open(path, "rb") as f:
        for n, raw in enumerate(f, 1):
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if isinstance(ev, dict):
                out.append((n, ev))
    return out


def fork_point(ix: dict, run: dict) -> str | None:
    """The uuid of the last main-thread transcript entry before the run's first message, or None when
    the run starts the session (nothing to keep)."""
    first_line = run["turns"][0]["line"]
    best = None
    for n, ev in _entries(ix["transcript"]):
        if n >= first_line:
            break
        if ev.get("uuid") and not ev.get("isSidechain") and ev.get("type") in ("user", "assistant", "system"):
            best = ev["uuid"]
    return best


def _turn_text(entries: list, lo_line: int, hi_line: int | None) -> list:
    out = []
    for n, ev in entries:
        if n < lo_line or (hi_line is not None and n > hi_line):
            continue
        text = pg.user_text(ev)
        if text is not None:
            out.append(f"user: {text}")
        elif ev.get("type") == "assistant" and not ev.get("isSidechain"):
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
                if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).strip():
                    out.append("you: " + str(b["text"]).strip())
    return out


def seed(sid: str, ix: dict, cfg: dict, cut: dict) -> str:
    """The first message of the new life: why it exists, the page table, and every turn from the cut
    run onward verbatim, loud runs (the cut one included) as handles only."""
    entries = _entries(ix["transcript"])
    turns = ix["turns"]
    pairs = [(r, loud) for r, loud in pg.flagged_runs(sid, ix, cfg, seg=ix["seg"]) if r["lo"] >= cut["lo"]]
    blocks = []
    for r, loud in pairs:
        h = pg.handle(sid, r)
        if loud:
            blocks.append(f"[loud] {h} (private; left behind; load only if the user raises it)")
            continue
        lo = turns[r["lo"]]["line"]
        hi = turns[r["hi"] + 1]["line"] - 1 if r["hi"] + 1 < len(turns) else None
        blocks.append("\n".join([f"[{h}]"] + _turn_text(entries, lo, hi)))
    recap = "\n\n".join(blocks)
    while len(recap) > SEED_CAP and len(blocks) > 1:
        blocks.pop(0)
        recap = "(older turns after the fork omitted)\n\n" + "\n\n".join(blocks)
    table = pg.pages(sid, ix, cfg, before_seg=ix["seg"] + 1)
    return ("[Pandemonium: this session was reincarnated. A loud run (private material) was near the live "
            "turn while the topic had moved on, so the conversation was forked from just before it and the "
            "turns since are replayed below, verbatim, with loud runs as handles only. Don't ask about or "
            "guess at what a loud run held; load one only if the user raises it.]\n\n"
            f"{table}\n\nSince the fork:\n\n{recap}\n\n[End of replay. The user's new message follows.]")
