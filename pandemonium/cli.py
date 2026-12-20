"""pan: a thin client for pandemoniumd.

  pan                        the cockpit (a TUI: every instance, the permission queue, the context map)
  pan ls
  pan start|stop|restart NAME
  pan ask NAME "text"        prints the reply; tool calls it needs are asked here when on a terminal
  pan ask NAME --here "text" the same, with this folder attached (reads and edits under it are granted)
  pan interrupt NAME
  pan reincarnate NAME       next ask starts a fresh session seeded with this one's page table
  pan pages NAME             the instance's context map
  pan turns NAME [N] [--jsonl]   its last N turns as remembered / used / did; --jsonl is the export, one turn
                             per line (a resident's come from its vessel, as its own rules allow)
  pan policy NAME [locked|safe|nobrakes|default]   show NAME's policy and the presets, or install one
                             (default removes the file: safe)
  pan perms                  tool calls waiting on a person, from any instance
  pan allow PID | pan deny PID [why]
  pan watch                  every event, as JSON lines
  pan bus on|off [NAME]      the Babelr kill switch: off holds every DM (for one daemon, or all)
  pan held                   DMs the bus held instead of delivering, and why
  pan pickup NAME on|off      the kill switch for taking approved Plans work (bus off stops it too)
"""

from __future__ import annotations

import json
import socket
import sys

from . import wire


def connect(path=None) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(str(path or wire.socket_path()))
    except OSError:
        sys.exit(f"pan: pandemoniumd isn't running ({path or wire.socket_path()})")
    return s


def lines(s: socket.socket):
    buf = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            obj = wire.loads(line)
            if obj is not None:
                yield obj


def one(req: dict) -> dict:
    s = connect()
    s.sendall(wire.dumps(req))
    for obj in lines(s):
        return obj
    return {"ok": False, "error": "no reply"}


def ask(name: str, text: str, out=sys.stdout, interactive=None, here: str | None = None) -> int:
    interactive = sys.stdin.isatty() if interactive is None else interactive
    s = connect()
    s.sendall(wire.dumps({"op": "ask", "name": name, "text": text, **({"here": here} if here else {})}))
    for ev in lines(s):
        if "ok" in ev and not ev["ok"]:
            print(f"pan: {ev.get('error')}", file=sys.stderr)
            return 1
        kind = ev.get("ev")
        if kind == "perm":
            shown = json.dumps(ev.get("input"))[:300]
            if interactive:
                a = input(f"[{name} wants {ev.get('tool')} {shown} — allow? y/N] ").strip().lower()
                one({"op": "answer", "pid": ev["pid"], "allow": a in ("y", "yes")})
            else:
                print(f"[{name} is waiting on {ev.get('tool')}: pan allow {ev['pid']}]", file=sys.stderr)
        elif kind == "reincarnated":
            print(f"[{name} reincarnated; left behind {', '.join(ev.get('left') or [])}]", file=sys.stderr)
        elif kind == "done":
            print(ev.get("reply") or "", file=out)
            return 0
        elif kind == "error":
            print(f"pan: {ev.get('error')}", file=sys.stderr)
            return 1
    return 1


PRESETS = ("locked", "safe", "nobrakes", "default")


def policy_cmd(name: str, preset: str | None) -> int:
    """Show or install a policy. Installing is a person's hand: refused from inside an instance (and the
    permission layer refuses `pan policy` as self-reach before it ever runs)."""
    import os
    from importlib import resources
    from . import policy, registry
    if name not in registry.names():
        print(f"pan: no instance named {name!r}", file=sys.stderr)
        return 1
    path = policy.path() / f"{name}.json"
    if preset is None:
        print(f"{name}: {policy.preset_name(name)}" + (f"  ({path})" if path.exists() else ""))
        print("\npresets (pan policy NAME PRESET):")
        for p, line in policy.PRESETS.items():
            print(f"  {p:9} {line}")
        return 0
    if preset not in PRESETS:
        print(f"pan: preset is one of {', '.join(PRESETS)}", file=sys.stderr)
        return 2
    if os.environ.get("PANDEMONIUM_INSTANCE"):
        print("pan: refused: a policy is installed by a person, not from inside an instance", file=sys.stderr)
        return 1
    if preset == "default":
        if path.exists():
            path.unlink()
        print(f"{name}: safe (the default; no policy file)")
        return 0
    text = resources.files("pandemonium").joinpath("presets", f"{preset}.json").read_text()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    print(f"{name}: {preset} installed at {path}. It applies on its next tool call.")
    return 0


def main(argv=None) -> int:
    a = sys.argv[1:] if argv is None else argv
    if not a or a[0] == "cockpit":
        from .cockpit import run
        return run()
    if a[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    cmd = a[0]
    if cmd == "ls":
        r = one({"op": "ls"})
        for i in r.get("instances", []):
            if i.get("resident"):
                state = ("busy" if i["busy"] else "watching") if i["running"] else "not following"
                note = "" if i.get("open") is not False else "  traces not open to this reader"
                note += f"  ({i['why']})" if i.get("why") and not i["running"] else ""
                print(f"{i['name']:16} {state:8} [resident, watch-only] viewer={i.get('viewer')}{note}")
                continue
            state = ("busy" if i["busy"] else "idle") if i["running"] else "stopped"
            from . import policy
            extra = f" [{i['tier']}]" if i.get("tier") else ""
            extra += f" policy={policy.preset_name(i['name'])}"
            extra += f" held={i['held']}" if i.get("held") else ""
            extra += f" pickup={i['pickup']}" if i.get("pickup") else ""
            extra += "".join(f"  owner {o} is DOWN" for o in i.get("owners_down") or [])
            print(f"{i['name']:16} {state:8} queued={i['queued']} restarts={i['restarts']} "
                  f"sid={(i['sid'] or '-')[:8]}{extra}")
        return 0 if r.get("ok") else 1
    if cmd == "policy" and len(a) in (2, 3):
        return policy_cmd(a[1], a[2] if len(a) == 3 else None)
    if cmd == "pages" and len(a) == 2:
        r = one({"op": "pages", "name": a[1]})
        print(r.get("pages") if r.get("ok") else f"pan: {r.get('error')}")
        return 0 if r.get("ok") else 1
    if cmd == "turns" and len(a) >= 2:
        rest = [x for x in a[2:] if x != "--jsonl"]
        r = one({"op": "turns", "name": a[1], "n": int(rest[0]) if rest and rest[0].isdigit() else 20})
        if not r.get("ok"):
            print(f"pan: {r.get('error')}", file=sys.stderr)
            return 1
        from . import turns as tn
        if "--jsonl" in a:
            sys.stdout.write(tn.export_jsonl(r.get("turns") or []))
            return 0
        if r.get("note"):
            print(r["note"])
        for t in r.get("turns") or []:
            print(tn.label(t))
        return 0
    if cmd in ("start", "stop", "restart", "interrupt", "reincarnate") and len(a) == 2:
        r = one({"op": "renew" if cmd == "reincarnate" else cmd, "name": a[1]})
    elif cmd == "ask" and len(a) >= 3:
        if a[2] == "--here" and len(a) >= 4:
            import os
            return ask(a[1], " ".join(a[3:]), here=os.getcwd())
        return ask(a[1], " ".join(a[2:]))
    elif cmd == "perms":
        r = one({"op": "perms"})
        for p in r.get("perms", []):
            print(f"{p['pid']}  {p['name']:12} {p['tool']:10} {json.dumps(p.get('input'))[:120]}")
        return 0
    elif cmd in ("allow", "deny") and len(a) >= 2:
        r = one({"op": "answer", "pid": a[1], "allow": cmd == "allow",
                 "why": " ".join(a[2:]) or None})
    elif cmd == "bus" and len(a) in (2, 3) and a[1] in ("on", "off"):
        r = one({"op": "bus", "on": a[1] == "on", "name": a[2] if len(a) == 3 else None})
    elif cmd == "pickup" and len(a) == 3 and a[2] in ("on", "off"):
        if a[2] == "on" and os.environ.get("PANDEMONIUM_INSTANCE"):
            print("pan: pickup is turned on by a person, not from inside an instance", file=sys.stderr)
            return 1
        r = one({"op": "pickup", "name": a[1], "on": a[2] == "on"})
        if r.get("ok") and not r.get("configured"):
            print(f'{a[1]} has no "pickup" in its instance file, so there is nothing to run either way')
    elif cmd == "held":
        r = one({"op": "held"})
        groups: dict = {}
        for h in r.get("held", []):
            key = (h["name"], h.get("sender"), h["why"])
            groups[key] = groups.get(key, 0) + 1
        for (name, sender, why), n in groups.items():
            print(f"{name:12} {n} from @{sender}: {why}")
        print("(the text stays in Babelr; read it there as the daemon, or ask its owner)" if groups else "nothing held")
        return 0
    elif cmd == "watch":
        s = connect()
        s.sendall(wire.dumps({"op": "watch"}))
        for ev in lines(s):
            print(json.dumps(ev), flush=True)
        return 0
    else:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    if not r.get("ok"):
        print(f"pan: {r.get('error') or 'failed'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
