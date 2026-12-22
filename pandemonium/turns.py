"""Select a turn: remembered / used / did (Plans "Show the work", e17b7f32), for familiars and residents alike.

The same house.turn-columns/1 shape daemon-core's vessel serves (cass-vessel backend/turn_columns.py):

- remembered: what went into the context, by section, with the items noted in it.
- used: which of those the turn drew on, by wording, when the daemon's vessel marks it (lever
  used_marks); otherwise not computed, and the column says why, never guesses.
- did: every tool call in order, each marked message, write or tool, with what the reader may see of it;
  then how the turn ended.

A resident's columns come from its vessel (GET /record/traces/columns), built there from traces already
shaped by the daemon's own rules, so a withheld part arrives withheld with its reason. A familiar's come from
its own turn traces (trace.py, STATE/traces/NAME/*.jsonl). Those carry the context as Claude Code reports it
(sections and token counts, memory files by path) and tool inputs as the stream's brief; the stream has no
tool results, so none are shown.

`export_jsonl` is the analysis export: one turn per line.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

from . import residents, wire

SCHEMA = "house.turn-columns/1"
MESSAGES = re.compile(r"(^|_)(send|reply|say|dm|reach|post|publish|share|email|message|notify)(_|$)")
WRITES = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
USED_FAMILIAR = ("not computed: a familiar's trace keeps which files and sections went in, not their text, so "
                 "there's nothing to compare the reply against")


def kind_of(tool: str) -> str:
    name = str(tool or "")
    if MESSAGES.search(name.lower().split("__")[-1]):
        return "message"
    return "write" if name in WRITES else "tool"


def familiar_columns(t: dict) -> dict:
    ctx = t.get("context") or {}
    sections = [{k: s.get(k) for k in ("section", "group", "tokens", "items") if s.get(k) is not None}
                for s in ctx.get("sections") or []]
    remembered = {"sections": sections, "cut": list(ctx.get("cut") or []),
                  "items": sum(len(s.get("items") or []) for s in sections)}
    if not sections:
        remembered["note"] = "no context breakdown came back for this turn"
    actions = []
    for s in t.get("steps") or []:
        for c in s.get("tool_calls") or []:
            name = str(c.get("name") or "?")
            actions.append({"step": s.get("n"), "at": s.get("at"), "name": name, "kind": kind_of(name),
                            "id": c.get("id"), "input": c.get("input")})
    end = t.get("end") or {}
    did = {"actions": actions, "counts": {k: sum(1 for a in actions if a["kind"] == k)
                                          for k in ("message", "write", "tool")},
           "status": end.get("status"), "reason": end.get("reason") or end.get("error")}
    if end.get("reply") is not None:
        did["reply"] = end["reply"]
    return {"schema": SCHEMA, "agent": t.get("agent"), "turn": t.get("turn"), "kind": t.get("kind"),
            "trigger": t.get("trigger"), "started_at": t.get("started_at"), "ended_at": t.get("ended_at"),
            "level": "full", "access": None, "source": "pandemonium",
            "input": t.get("input"), "remembered": remembered,
            "used": {"computed": False, "marks": [], "why": USED_FAMILIAR}, "did": did}


def familiar(name: str, limit: int = 20) -> list:
    """The familiar's last `limit` turns, newest first, from its saved traces."""
    d = wire.state_dir() / "traces" / name
    out: list = []
    for f in sorted(d.glob("*.jsonl"), reverse=True) if d.is_dir() else []:
        rows = []
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        out += [familiar_columns(t) for t in reversed(rows) if isinstance(t, dict)]
        if len(out) >= limit:
            break
    return out[:limit]


def resident(spec: dict, limit: int = 20, days: int = 7) -> dict:
    """A resident's turns from its vessel, as its own rules let this reader see them."""
    q = urllib.parse.urlencode({"days": days, "limit": limit, "viewer": spec["viewer"]})
    req = urllib.request.Request(f"{spec['url']}/record/traces/columns?{q}",
                                 headers={"Authorization": f"Bearer {residents.token(spec['token_file'])}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        out = json.loads(r.read())
    if not isinstance(out, dict):
        raise ValueError("the vessel's answer wasn't an object")
    return {"turns": list(out.get("turns") or []), "note": out.get("note")}


def export_jsonl(turns: list) -> str:
    return "".join(json.dumps(t, ensure_ascii=False, default=str) + "\n" for t in turns)


# ---- as the cockpit shows them ----------------------------------------------------------------------------------

def label(t: dict) -> str:
    at = str(t.get("started_at") or "")[:16].replace("T", " ")
    what = t.get("trigger") or t.get("kind") or "turn"
    did = t.get("did") or {}
    c = did.get("counts") or {}
    n = sum(c.values()) if c else 0
    status = did.get("status") or ("withheld" if did.get("withheld") else "")
    return f"{at}  {what}  {n} action{'s' * (n != 1)}  {status}".rstrip()


def _v(v, width: int = 160) -> str:
    s = residents.shown(v)
    return s if len(s) <= width else s[:width - 1] + "…"


def remembered_text(t: dict) -> str:
    r = t.get("remembered") or {}
    if isinstance(r.get("withheld"), str) and not r.get("sections"):
        return f"[{r['withheld']}]"
    lines = []
    for s in r.get("sections") or []:
        size = f" · {s['tokens']} tok" if s.get("tokens") is not None else (
            f" · {s['chars']} chars" if s.get("chars") is not None else "")
        lines.append(f"{s.get('section')}{size}")
        for it in s.get("items") or []:
            lines.append(f"  {it.get('source') or '?'} {it.get('id') or ''}".rstrip())
    for c in r.get("cut") or []:
        lines.append(f"cut: {c if isinstance(c, str) else json.dumps(c)}")
    if r.get("note"):
        lines.append(f"({r['note']})")
    if isinstance(r.get("withheld"), str):
        lines.append(f"[retrieved text {r['withheld']}]")
    return "\n".join(lines) or "nothing recorded"


def used_text(t: dict) -> str:
    u = t.get("used") or {}
    if u.get("withheld"):
        return f"[{u['withheld']}]"
    if not u.get("computed"):
        return u.get("why") or "not computed"
    lines = [u.get("label") or "Drew on"]
    for m in u.get("marks") or []:
        ov = m.get("overlap") or {}
        where = ", ".join(ov.get("where") or [])
        run = f", {ov['longest_run_words']} words" if ov.get("longest_run_words") else ""
        lines.append(f"  {m.get('source') or '?'} {m.get('id') or ''} ({m.get('method')}{run}"
                     f"{': ' + where if where else ''})")
    if not u.get("marks"):
        lines.append("  nothing marked")
    if u.get("hidden_marks"):
        lines.append(f"  [{u['hidden_marks']} more, in tool input withheld from you]")
    # An item with no mark isn't "unused": the method misses paraphrase (the vessel says so).
    lines.append(f"unmarked: {u.get('unmarked') or 'no sign in the output'}")
    return "\n".join(lines)


def did_text(t: dict) -> str:
    d = t.get("did") or {}
    if isinstance(d.get("withheld"), str):
        return f"[{d['withheld']}]"
    lines = []
    for a in d.get("actions") or []:
        mark = {"message": "✉", "write": "✎"}.get(a.get("kind"), "·")
        lines.append(f"{mark} {a.get('name')} {_v(a.get('input'))}".rstrip())
        if "result" in a:
            lines.append(f"   ↳ {_v(a.get('error') or a.get('result'))}")
    for part, why in (d.get("withheld") or {}).items() if isinstance(d.get("withheld"), dict) else []:
        lines.append(f"[{part}: {why}]")
    end = d.get("status") or "?"
    lines.append(f"■ {end}" + (f" ({d['reason']})" if d.get("reason") else ""))
    reply = d.get("reply") if d.get("reply") is not None else d.get("reply_digest")
    if reply is not None:
        lines.append(_v(reply, 600))
    return "\n".join(lines)
