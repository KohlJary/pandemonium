"""pan cockpit: the decision demon's chair. A thin Textual client for pandemoniumd.

  ┌ instances ───────┐┌ robokohl ────────────────────────────┐┌ waiting on you ─────────┐
  │▶ robokohl  idle  ││ > what's on the queue?               ││▶ robokohl Write notes.md │
  │  daedalus  stop  ││ · Read queue/today.md                ││  daedalus Bash git push  │
  │                  ││ Three items: ...                     │├ context map ─────────────┤
  │                  ││ ⟲ reincarnated; left behind p3       ││ p1 setup  p2 bus  p3 …   │
  └──────────────────┘└──────────────────────────────────────┘└──────────────────────────┘
  [ ask robokohl … ]
   a allow  d deny  i interrupt  r reincarnate  s start/stop  m map  q quit

One pane per instance (its stream of asks, tool calls and replies), the permission queue from every
instance as one list, and the selected instance's context map. Everything comes from one `watch`
connection; nothing is polled. The cockpit holds no keys and stores nothing: close it and the
daemons carry on.
"""

from __future__ import annotations

import json
import socket

from . import cli, wire


def request(req: dict) -> dict:
    try:
        return cli.one(req)
    except SystemExit as e:
        return {"ok": False, "error": str(e)}


def make_app():
    from textual import work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical
    from textual.widgets import Footer, Input, ListItem, ListView, Label, RichLog, Static

    class Cockpit(App):
        CSS = """
        #left { width: 26; border: round $accent; }
        #mid { border: round $accent; }
        #right { width: 44; }
        #perms { height: 1fr; border: round $warning; }
        #map { height: 1fr; border: round $accent; }
        #ask { dock: bottom; }
        """
        TITLE = "pandemonium"
        BINDINGS = [
            Binding("a", "allow", "allow"), Binding("d", "deny", "deny"),
            Binding("i", "interrupt", "interrupt"), Binding("r", "renew", "reincarnate"),
            Binding("s", "toggle", "start/stop"), Binding("m", "map", "map"),
            Binding("tab", "focus_next", "next", show=False), Binding("q", "quit", "quit"),
        ]

        def __init__(self):
            super().__init__()
            self.logs: dict[str, list[str]] = {}
            self.selected: str | None = None
            self.perms: list[dict] = []
            self.streamed: set = set()  # ask ids whose text arrived as it was written
            self.sock = None  # the watch connection, closed on exit so its thread ends
            self.closing = False

        def compose(self) -> ComposeResult:
            with Horizontal():
                yield ListView(id="left")
                yield RichLog(id="mid", wrap=True, markup=False)
                with Vertical(id="right"):
                    yield ListView(id="perms")
                    yield Static("", id="map")
            yield Input(placeholder="ask the selected instance (enter sends)", id="ask")
            yield Footer()

        def on_mount(self) -> None:
            self.query_one("#left").border_title = "instances"
            self.query_one("#perms").border_title = "waiting on you"
            self.query_one("#map").border_title = "context map"
            self.refresh_instances()
            self.refresh_perms()
            self.watch_events()

        # ---- state from the supervisor ----
        def refresh_instances(self) -> None:
            r = request({"op": "ls"})
            lv = self.query_one("#left", ListView)
            lv.clear()
            if not r.get("ok"):
                self.say("*", f"pandemoniumd: {r.get('error')}")
                return
            for i in r.get("instances", []):
                state = "busy" if i.get("busy") else ("idle" if i.get("running") else "stop")
                extra = f" held {i['held']}" if i.get("held") else ""
                extra += " DOWN" if i.get("owners_down") else ""
                item = ListItem(Label(f"{i['name']:12} {state}{extra}"))
                item.instance = i["name"]
                lv.append(item)
                self.logs.setdefault(i["name"], [])
            if self.selected is None and r.get("instances"):
                self.select(r["instances"][0]["name"])

        def refresh_perms(self) -> None:
            r = request({"op": "perms"})
            self.perms = r.get("perms", []) if r.get("ok") else []
            lv = self.query_one("#perms", ListView)
            lv.clear()
            for p in self.perms:
                shown = p.get("input")
                shown = shown if isinstance(shown, str) else json.dumps(shown)
                why = f"[{p['why']}] " if p.get("why") else ""
                item = ListItem(Label(f"{p.get('name')} {why}{p.get('tool')} {shown[:80]}"))
                item.pid = p["pid"]
                lv.append(item)
            lv.border_title = f"waiting on you ({len(self.perms)})"

        def select(self, name: str) -> None:
            self.selected = name
            mid = self.query_one("#mid", RichLog)
            mid.clear()
            mid.border_title = name
            for line in self.logs.get(name, []):
                mid.write(line)
            self.query_one("#ask", Input).placeholder = f"ask {name} (enter sends)"
            self.action_map()

        def say(self, name: str, line: str) -> None:
            self.logs.setdefault(name, []).append(line)
            del self.logs[name][:-2000]
            if name == self.selected:
                self.query_one("#mid", RichLog).write(line)

        @work(thread=True, exclusive=True, group="watch")
        def watch_events(self) -> None:
            while True:
                try:
                    s = cli.connect()
                except SystemExit as e:
                    self.call_from_thread(self.say, self.selected or "*", str(e))
                    return
                self.sock = s
                s.sendall(wire.dumps({"op": "watch"}))
                try:
                    for ev in cli.lines(s):
                        self.call_from_thread(self.on_supervisor_event, ev)
                except OSError:
                    pass
                s.close()
                if self.closing:
                    return

        def on_supervisor_event(self, ev: dict) -> None:
            kind, name = ev.get("ev"), ev.get("name") or "*"
            if kind == "text":
                self.streamed.add(ev.get("id"))
                self.say(name, ev.get("text") or "")
            elif kind == "tool":
                self.say(name, f"· {ev.get('tool')} {ev.get('input') or ''}")
            elif kind == "perm":
                why = f" ({ev['why']})" if ev.get("why") else ""
                self.say(name, f"? {ev.get('tool')} is waiting on you{why} (a / d)")
            elif kind == "policy" and ev.get("decision") == "deny":
                self.say(name, f"⛔ {ev.get('tool')} refused: {ev.get('why')}")
                self.refresh_perms()
            elif kind == "answered":
                self.refresh_perms()
            elif kind == "reincarnated":
                left = ", ".join(ev.get("left") or []) or "nothing"
                self.say(name, f"⟲ reincarnated; left behind {left}")
                if name == self.selected:
                    self.action_map()
            elif kind == "error":
                self.say(name, f"! {ev.get('error')}")
            elif kind == "bus_held":
                self.say(name, f"✉ held from @{ev.get('sender')}: {ev.get('why')}")
            elif kind == "done":
                if ev.get("id") not in self.streamed and ev.get("reply"):
                    self.say(name, ev["reply"])
                self.streamed.discard(ev.get("id"))
                self.say(name, "")
            if kind in ("started", "done", "error", "ready", "reincarnated", "bus_held", "bus_wake"):
                self.refresh_instances()
                self.refresh_perms()

        def on_unmount(self) -> None:
            self.closing = True
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        # ---- actions ----
        def on_list_view_selected(self, event: ListView.Selected) -> None:
            if getattr(event.item, "instance", None):
                self.select(event.item.instance)

        def on_input_submitted(self, event: Input.Submitted) -> None:
            text = event.value.strip()
            if not text or not self.selected:
                return
            event.input.value = ""
            self.say(self.selected, f"> {text}")
            self.ask(self.selected, text)

        @work(thread=True)
        def ask(self, name: str, text: str) -> None:
            try:
                s = cli.connect()
            except SystemExit as e:
                self.call_from_thread(self.say, name, f"! {e}")
                return
            s.sendall(wire.dumps({"op": "ask", "name": name, "text": text}))
            for ev in cli.lines(s):  # the watch connection shows the stream; this just holds the ask open
                if ev.get("ok") is False:
                    self.call_from_thread(self.say, name, f"! {ev.get('error')}")
                    break
                if ev.get("ev") in ("done", "error"):
                    break
            s.close()

        def _perm(self) -> dict | None:
            lv = self.query_one("#perms", ListView)
            item = lv.highlighted_child
            pid = getattr(item, "pid", None)
            return next((p for p in self.perms if p["pid"] == pid), self.perms[0] if self.perms else None)

        def action_allow(self) -> None:
            p = self._perm()
            if p:
                request({"op": "answer", "pid": p["pid"], "allow": True})
                self.say(p.get("name") or "*", f"✓ allowed {p.get('tool')}")
                self.refresh_perms()

        def action_deny(self) -> None:
            p = self._perm()
            if p:
                request({"op": "answer", "pid": p["pid"], "allow": False, "why": "Denied from the cockpit."})
                self.say(p.get("name") or "*", f"✗ denied {p.get('tool')}")
                self.refresh_perms()

        def action_interrupt(self) -> None:
            if self.selected:
                request({"op": "interrupt", "name": self.selected})

        def action_renew(self) -> None:
            if self.selected:
                r = request({"op": "renew", "name": self.selected})
                if not r.get("ok"):
                    self.say(self.selected, "! not running")

        def action_toggle(self) -> None:
            if not self.selected:
                return
            r = request({"op": "ls"})
            me = next((i for i in r.get("instances", []) if i["name"] == self.selected), {})
            request({"op": "stop" if me.get("running") else "start", "name": self.selected})
            self.refresh_instances()

        def action_map(self) -> None:
            if self.selected:
                r = request({"op": "pages", "name": self.selected})
                self.query_one("#map", Static).update(str(r.get("pages") if r.get("ok") else r.get("error")))

    return Cockpit()


def run() -> int:
    make_app().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
