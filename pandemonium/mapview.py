"""The cockpit's context map, as data and text (no Textual here, so it tests without an app).

A shallow tree, list-then-detail in the lazygit way (the pattern Wonderland's TUI uses):

  base: persona, CLAUDE.md, tools        12.0k tok
  ● Pandemonium bus live test  ab12cd34:0-3 · 04:31 · 4 turns · 4.1k tok
      ├ resent the DM after the key fix…
      └ …
  ○ Pivot markers in pages     ab12cd34:4-9 · 03:10 · 6 turns
  ● [loud] ab12cd34:10-11      04:40–04:52

A loud run is a handle and times, nothing else: no title, no turn text, here or in its detail.
"""

from __future__ import annotations

import json
from datetime import datetime

from rich.text import Text

BADGES = {"in": "●", "out": "○", "loud": "[loud]", "carried": "⟲"}
FILTERS = ("all", "window", "loud")
LOUD_NOTE = "private: load only if Kohl raises it, in their own words"


def tokens(n) -> str:
    if not isinstance(n, int):
        return ""
    return f"{n / 1000:.1f}k tok" if n >= 1000 else f"{n} tok"


def hhmm(ts) -> str:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except ValueError:
        return "?"


def span(run) -> str:
    a, b = hhmm(run.get("from")), hhmm(run.get("to"))
    return a if a == b else f"{a}–{b}"


def gauge(ctx, window, width: int = 12) -> str:
    if not ctx or not window:
        return ""
    fill = min(width, round(width * ctx / window))
    return "█" * fill + "·" * (width - fill)


def header(m: dict, flt: str = "all") -> Text:
    runs = m.get("runs") or []
    pct = round(100 * (m.get("ctx") or 0) / (m.get("window") or 1))
    t = Text.assemble(("context", "bold"), f" · {len(runs)} runs · {m.get('loud') or 0} loud")
    if m.get("ctx"):
        t.append(f" · {pct}% window ")
        t.append(gauge(m.get("ctx"), m.get("window")), "bold" if pct < 80 else "bold reverse")
    if flt != "all":
        t.append(f"  [showing: {flt}]", "italic")
    return t


def signature(m: dict) -> str:
    return json.dumps(m, sort_keys=True, default=str)


def visible(runs: list, flt: str) -> list:
    if flt == "window":
        return [r for r in runs if r.get("in_window")]
    if flt == "loud":
        return [r for r in runs if r.get("loud")]
    return list(runs)


def run_label(r: dict) -> Text:
    badge = BADGES["in"] if r.get("in_window") else BADGES["out"]
    meta = " · ".join(x for x in (r["handle"], span(r), f"{r.get('turns')} turns", tokens(r.get("tokens"))) if x)
    if r.get("loud"):
        return Text.assemble(f"{badge} ", (BADGES["loud"], "bold"), " ", (meta, "dim"))
    title = (r.get("title") or "(untitled)").replace("\n", " ")
    return Text.assemble(f"{badge} ", (title, "bold"), "  ", (meta, "dim"))  # the tree cuts at its edge


def turn_label(t: dict) -> Text:
    first = (t.get("text") or "").split("\n", 1)[0]
    return Text.assemble((hhmm(t.get("ts")), "dim"), " ", first[:60])


def base_label(m: dict) -> Text:
    return Text.assemble(("base: persona, CLAUDE.md, tools", "dim italic"), "  ", (tokens(m.get("base")), "dim"))


def groups(m: dict) -> list:
    """[(group, [parts])] in the order the supervisor sent them."""
    out: dict = {}
    for p in m.get("parts") or []:
        out.setdefault(p["group"], []).append(p)
    return list(out.items())


def _tok(p: dict) -> str:
    t = tokens(p.get("tokens"))
    return ("≈" + t) if t and p.get("approx") else t


def group_label(name: str, parts: list) -> Text:
    total = sum(int(p.get("tokens") or 0) for p in parts)
    bad = any(p.get("failed") or "✗" in str(p.get("status") or "") or "⚠" in str(p.get("status") or "")
              for p in parts)
    t = Text.assemble((name, "bold"), "  ", (tokens(total) if total else "", "dim"))
    if bad:
        t.append("  ⚠", "bold red")
    return t


def part_label(p: dict) -> Text:
    style = "red" if p.get("failed") or "✗" in str(p.get("status") or "") else ""
    t = Text(str(p.get("name")), style=style)
    if _tok(p):
        t.append(f"  {_tok(p)}", "dim")
    if p.get("status") and p.get("status") != "info":
        t.append(f"  {p['status']}", "bold red" if style or "⚠" in str(p["status"]) else "dim")
    return t


def detail(kind: str, data: dict | None, m: dict) -> Text:
    """The detail pane for the highlighted node. Plain Text objects: nothing in a title is read as markup."""
    data = data or {}
    if kind == "run" and data.get("loud"):
        return Text.assemble((f"[loud] {data['handle']}", "bold"), f"\n{span(data)} · {data.get('turns')} turns\n",
                             (LOUD_NOTE, "italic"))
    if kind == "run":
        where = "in the window" if data.get("in_window") else "paged out (R loads it back)"
        t = Text.assemble((data.get("title") or "(untitled)", "bold"),
                          f"\n{data['handle']} · {span(data)} · {data.get('turns')} turns · {where}")
        if data.get("tokens"):
            share = round(100 * data["tokens"] / (m.get("ctx") or data["tokens"]))
            t.append(f" · {tokens(data['tokens'])} ({share}% of context)")
        for it in (data.get("items") or [])[:8]:
            t.append("\n• ")
            t.append((it.get("text") or "").split("\n", 1)[0][:100])
        return t
    if kind == "turn":
        lines = (data.get("text") or "").split("\n")
        return Text.assemble((hhmm(data.get("ts")), "dim"), "\n", "\n".join(lines[:3])[:300])
    if kind == "base":
        t = Text("What every turn carries before the conversation. Expand it to check each piece loaded: "
                 f"system prompt, persona, CLAUDE.md and memory, hooks, tools, skills. About "
                 f"{tokens(m.get('base')) or '?'} at the session's first request.\n")
        for g, ps in groups(m):
            t.append("\n")
            t.append_text(group_label(g, ps))
        return t
    if kind == "group":
        t = Text.assemble((data.get("group", ""), "bold"), "\n")
        for p in data.get("parts") or []:
            t.append("\n")
            t.append_text(part_label(p))
        return t
    if kind == "part":
        t = Text.assemble((str(data.get("name")), "bold"))
        for k, label in (("status", "status"), ("path", "path"), ("kind", "type"), ("hash", "hash"),
                         ("lines", "lines"), ("note", "note")):
            if data.get(k) not in (None, ""):
                t.append(f"\n{label}: {data[k]}", "bold red" if k == "status" and ("✗" in str(data[k]) or
                                                                                  "⚠" in str(data[k])) else "")
        if _tok(data):
            t.append(f"\ntokens: {_tok(data)}")
        if data.get("preview"):
            t.append("\n\n")
            t.append(data["preview"], "dim")
        return t
    runs = m.get("runs") or []
    if not runs:
        return Text("No session yet. Ask the instance something and its pages appear here.\n"
                    "Keys: Enter expand · f filter · R recall · L mark loud · X reincarnate before")
    out = sum(1 for r in runs if not r.get("in_window"))
    return Text(f"{len(runs)} runs, {out} paged out, {m.get('loud') or 0} loud. "
                f"{tokens(m.get('ctx'))} of {tokens(m.get('window'))} in use.\n"
                "Enter expand · f filter · R recall · L mark loud · X reincarnate before")
