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
from pathlib import Path

from . import cli, residents, wire


def short(p: str) -> str:
    home = str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


def request(req: dict) -> dict:
    try:
        return cli.one(req)
    except SystemExit as e:
        return {"ok": False, "error": str(e)}


HELP = """pandemonium: the cockpit

Instances (left): each is a familiar or daemon pandemoniumd keeps alive, with its own session,
  persona and memory. Pick one with ↑↓ (or click). Closing the cockpit stops nothing.
The stream (middle): what you asked, its tool calls as they happen, and its replies.
Waiting on you (top right): tool calls from every instance that need a person, with the reason.
  Nobody answers in 10 minutes and it's denied.
Context map (bottom right): the selected instance's pages; loud ones stay pointers.
t        the selected one's recent turns: pick one to see remembered / used / did (Esc closes)
Residents (marked "watch"): daemon-core daemons their own vessels run, followed live, watch-only.
  You see as much of their sessions as their own rules allow; a withheld part says how big and why.

Typing goes to the ask box. Enter sends, and wakes a stopped instance.
Esc leaves the ask box (Esc again returns). Then:
  a / d   allow / deny the highlighted (or first) item in the queue
  i       interrupt what the instance is doing
  r       reincarnate: the next ask starts a fresh session seeded with the map
  s       start or stop the instance
  m       hide or show the right column (queue and map) for a full-width stream
  f       filter the map: all → in the window → loud
  in the map: the detail follows the cursor · Enter expands · R recall a run · L mark it loud
              X reincarnate before it
  y / Y   copy the last reply / its last code block to the clipboard
  ?       this help        q  quit (the daemons carry on)

Select text in the stream with the mouse; Ctrl+C copies it. (Shift+drag uses your terminal's own
selection instead.)

How far a familiar can go (pan policy NAME PRESET; shown in the instance list):
  locked    read and search its own folder; everything else asks
  safe      the default: read anywhere, edit its own and attached folders, look-and-build commands
  nobrakes  anything your user can do, without asking. We fucking mean it.
Self-reach, the eval wall, other daemons' data and your name going out stop every preset.

Same things from a shell: pan ls · pan ask NAME "..." · pan perms · pan allow ID"""


def make_app(here: str | None = None):
    """`here`: the folder the cockpit was launched in. Asks carry it, so a familiar works there (policy.attachable:
    never /, ~ or above; then nothing is attached)."""
    import os
    from . import policy
    here = here if here is not None else os.getcwd()
    here = here if policy.attachable(here) else None
    from textual import work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.screen import ModalScreen
    from textual.message import Message
    from textual.widgets import Footer, ListItem, ListView, Label, Log, Static, TextArea, Tree
    from . import mapview as mv
    from . import turns as tn

    class Confirm(ModalScreen):
        CSS = "Confirm { align: center middle; } #confirm { width: 70; border: round $warning; padding: 1 2; }"
        BINDINGS = [Binding("y", "yes", "yes"), Binding("n,escape", "no", "no")]

        def __init__(self, question: str):
            super().__init__()
            self.question = question

        def compose(self) -> ComposeResult:
            yield Static(f"{self.question}\n\ny: yes   n: no", id="confirm")

        def action_yes(self) -> None:
            self.dismiss(True)

        def action_no(self) -> None:
            self.dismiss(False)

    class AskBox(TextArea):
        """The ask box: multi-line, grows with its text. Enter sends; Ctrl+J or Shift+Enter adds a line."""

        class Sent(Message):
            def __init__(self, text: str):
                super().__init__()
                self.text = text

        async def _on_key(self, event) -> None:
            if event.key == "enter":
                event.prevent_default()
                event.stop()
                if self.text.strip():
                    self.post_message(self.Sent(self.text))
                self.clear()
                return
            if event.key in ("ctrl+j", "shift+enter"):
                event.prevent_default()
                event.stop()
                self.insert("\n")
                return
            await super()._on_key(event)

    class Help(ModalScreen):
        CSS = "Help { align: center middle; } #help { width: 76; border: round $accent; padding: 1 2; }"
        BINDINGS = [Binding("escape,question_mark,q", "app.pop_screen", "close")]

        def compose(self) -> ComposeResult:
            yield Static(HELP, id="help")

    class Turns(ModalScreen):
        """Select a turn: its remembered / used / did, side by side (turns.py)."""
        CSS = """
        Turns { align: center middle; }
        #turnsbox { width: 96%; height: 92%; border: round $accent; }
        #turnlist { height: 9; border-bottom: solid $accent; }
        #cols { height: 1fr; }
        .col { width: 1fr; height: 1fr; border-left: solid $accent; padding: 0 1; }
        #turnnote { height: auto; color: $text-muted; }
        """
        BINDINGS = [Binding("escape,t,q", "app.pop_screen", "close")]

        def __init__(self, name: str, reply: dict):
            super().__init__()
            self.who, self.turns = name, list(reply.get("turns") or [])
            self.note = reply.get("note") or ("" if reply.get("ok") else str(reply.get("error") or ""))

        def compose(self) -> ComposeResult:
            with Vertical(id="turnsbox"):
                yield Static(self.note or f"{len(self.turns)} recent turns · ↑↓ pick · Esc closes", id="turnnote")
                yield ListView(*[ListItem(Label(tn.label(t))) for t in self.turns], id="turnlist")
                with Horizontal(id="cols"):
                    for key in ("remembered", "used", "did"):
                        with VerticalScroll(classes="col") as box:
                            box.border_title = key
                            yield Static("", id=f"col-{key}")

        def on_mount(self) -> None:
            self.query_one("#turnsbox").border_title = f"{self.who}: select a turn"
            if self.turns:
                self.query_one("#turnlist", ListView).index = 0
                self.show(0)
            else:
                self.query_one("#col-did", Static).update("no turns recorded yet")

        def show(self, i: int) -> None:
            from rich.text import Text
            t = self.turns[i]
            for key, fn in (("remembered", tn.remembered_text), ("used", tn.used_text), ("did", tn.did_text)):
                self.query_one(f"#col-{key}", Static).update(Text(fn(t)))

        def on_list_view_highlighted(self, event) -> None:
            lv = self.query_one("#turnlist", ListView)
            if lv.index is not None and 0 <= lv.index < len(self.turns):
                self.show(lv.index)

    class Cockpit(App):
        CSS = """
        #left { width: 30; border: round $accent; }
        #center { width: 1fr; min-width: 60; border: round $accent; }
        #mid { height: 1fr; }
        #right { width: 40; }
        #right.wide { width: 45%; }
        #right.hidden { display: none; }
        #perms { height: auto; min-height: 3; max-height: 35%; border: round $warning; }
        #mapbox { height: 1fr; border: round $accent; }
        #maphead { height: 1; }
        #mapsplit { height: 1fr; }
        #maptree { width: 1fr; height: 1fr; }
        #mapdetailbox { width: 1fr; height: 1fr; border-left: solid $accent; padding: 0 1; }
        #hint { height: 1; color: $text-muted; }
        #ask { height: auto; min-height: 3; max-height: 12; border: round $accent; }
        #ask:focus { border: round $success; }
        """
        TITLE = "pandemonium"
        # Letter keys act only when the ask box isn't focused (Esc leaves it): typing "dress" must never
        # deny, start and stop. The arrows pick an instance from anywhere.
        BINDINGS = [
            Binding("a", "allow", "allow"), Binding("d", "deny", "deny"),
            Binding("i", "interrupt", "interrupt"), Binding("r", "renew", "reincarnate"),
            Binding("s", "toggle", "start/stop"), Binding("m", "map", "map"),
            Binding("f", "map_filter", "map filter", show=False), Binding("R", "map_recall", "recall", show=False),
            Binding("L", "map_loud", "mark loud", show=False), Binding("X", "map_fork", "reincarnate before",
                                                                         show=False),
            Binding("t", "turns", "turns"),
            Binding("y", "yank", "copy reply"), Binding("Y", "yank_code", "copy code", show=False),
            Binding("question_mark", "help", "help"), Binding("q", "quit", "quit"),
            Binding("escape", "leave_ask", "leave the ask box", show=False),
            Binding("up", "pick(-1)", show=False), Binding("down", "pick(1)", show=False),
        ]

        def __init__(self):
            super().__init__()
            self.logs: dict[str, list[str]] = {}
            self.selected: str | None = None
            self.perms: list[dict] = []
            self.streamed: set = set()  # ask ids whose text arrived as it was written
            self.sock = None  # the watch connection, closed on exit so its thread ends
            self.closing = False
            self.running: dict[str, bool] = {}
            self.histories: set = set()  # instances whose past was loaded once
            self.last_reply: dict[str, str] = {}
            self.map_data: dict = {}
            self.map_sig: str | None = None
            self.map_filter = "all"
            self.expanded: dict[str, set] = {}  # instance -> run handles left open, kept across rebuilds
            self.cursor: dict[str, str] = {}  # instance -> handle under the cursor
            self.residents: set = set()  # daemon-core residents: watched, never asked or run from here

        def compose(self) -> ComposeResult:
            with Horizontal():
                yield ListView(id="left")
                with Vertical(id="center"):
                    yield Log(id="mid", highlight=False)  # Log, not RichLog: its text can be selected
                    yield AskBox(id="ask", soft_wrap=True, show_line_numbers=False)
                with Vertical(id="right"):
                    yield ListView(id="perms")
                    with Vertical(id="mapbox"):
                        yield Static("", id="maphead")
                        with Horizontal(id="mapsplit"):  # tree | detail, the detail following the cursor
                            yield Tree("context", id="maptree")
                            with VerticalScroll(id="mapdetailbox"):
                                yield Static("", id="mapdetail")
            yield Static("↑↓ pick a familiar · type + Enter to ask (Ctrl+J: new line) · Esc, then a/d to answer "
                         "the queue · ? help", id="hint")
            yield Footer()

        def on_mount(self) -> None:
            self.query_one("#left").border_title = "instances"
            self.query_one("#perms").border_title = "waiting on you"
            self.query_one("#mapbox").border_title = "context map"
            tree = self.query_one("#maptree", Tree)
            tree.show_root, tree.auto_expand = False, True  # Enter or a click opens and closes a run
            self.query_one("#ask").border_title = "ask"
            self.fit()
            self.refresh_instances()
            self.refresh_perms()
            self.watch_events()
            self.query_one("#ask", AskBox).focus()

        # ---- state from the supervisor ----
        def refresh_instances(self) -> None:
            r = request({"op": "ls"})
            self.attached = {i["name"]: i.get("attached") for i in r.get("instances", [])}
            lv = self.query_one("#left", ListView)
            lv.clear()
            if not r.get("ok"):
                self.say("*", f"pandemoniumd: {r.get('error')}")
                return
            self.residents = {i["name"] for i in r.get("instances", []) if i.get("resident")}
            for i in r.get("instances", []):
                if i.get("resident"):
                    state = "busy" if i.get("busy") else ("watch" if i.get("running") else "off")
                    state += " closed" if i.get("open") is False else ""
                    extra = ""
                else:
                    state = "busy" if i.get("busy") else ("idle" if i.get("running") else "stop")
                    state += f" {policy.preset_name(i['name']).split(' ')[0]}"
                    extra = f" held {i['held']}" if i.get("held") else ""
                extra += " DOWN" if i.get("owners_down") else ""
                item = ListItem(Label(f"{i['name']:12} {state}{extra}"))
                item.instance = i["name"]
                was = self.running.get(i["name"])
                self.running[i["name"]] = bool(i.get("running"))
                lv.append(item)
                self.logs.setdefault(i["name"], [])
                if i["name"] == self.selected and was is not None and was != self.running[i["name"]]:
                    self.select(i["name"])  # the empty state comes and goes with it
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
            if not self.perms:
                empty = ListItem(Label("nothing waiting on you"))
                empty.disabled = True
                lv.append(empty)
            lv.border_title = f"waiting on you ({len(self.perms)})"
            if self.perms and self.query_one("#right").has_class("hidden"):
                self.notify(f"{len(self.perms)} waiting on you (m shows the queue)", severity="warning")

        def select(self, name: str) -> None:
            self.selected = name
            mid = self.query_one("#mid", Log)
            mid.clear()
            self.query_one("#center").border_title = f"{name} @ {short(here)}" if here else name
            if name in self.residents:
                self.query_one("#center").border_title = f"{name} (resident, watch-only)"
            if not self.logs.get(name) and name not in self.histories and name not in self.residents:
                self.histories.add(name)
                self.load_history(name)
            for line in self.logs.get(name, []):
                self.write_mid(line)
            if not self.logs.get(name):
                if name in self.residents:
                    self.write_mid(f"{name} is a daemon-core resident: its own vessel runs it, and this pane shows its "
                                   f"sessions as they happen, as much as its own rules let this reader see. "
                                   f"Nothing is asked or run from here.")
                elif self.running.get(name):
                    self.write_mid(f"{name} is running and idle. Type below and press Enter to ask it.")
                else:
                    self.write_mid(f"{name} is stopped. Type below and press Enter to wake it (it resumes its last "
                              f"session), or press Esc then s to start it idle.")
            ask = self.query_one("#ask", AskBox)
            ask.placeholder = (f"{name} is watch-only" if name in self.residents else f"ask {name} (Enter sends)")
            ask.border_title = f"watching {name}" if name in self.residents else f"ask {name}"
            if not self.query_one("#right").has_class("hidden"):  # never toggle: only m does that
                self.refresh_map(force=True)

        def load_history(self, name: str) -> None:
            """The session's last few exchanges, so a pane isn't empty when the instance has a past."""
            r = request({"op": "history", "name": name, "n": 6})
            turns = r.get("turns") if r.get("ok") else []
            if not turns:
                return
            lines = ["(earlier in this session)"]
            for t in turns:
                if t.get("loud"):
                    lines.append(f"[loud page {t['loud']}: not shown]")
                else:
                    lines += [f"> {t.get('user')}", t.get("reply") or "", ""]
                    if t.get("reply"):
                        self.last_reply.setdefault(name, t["reply"])
            lines.append("(now)")
            self.logs[name] = lines + self.logs.get(name, [])

        def say(self, name: str, line: str) -> None:
            self.logs.setdefault(name, []).append(line)
            del self.logs[name][:-2000]
            if name == self.selected:
                self.write_mid(line)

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
            if ev.get("resident"):
                if kind == "trace":
                    return  # the whole session again, for analysis and the turn view; the stream already has it
                text = residents.line(ev)
                if text is not None:
                    self.say(name, text)
                if kind == "done":
                    if ev.get("reply"):
                        self.last_reply[name] = ev["reply"]
                    self.say(name, "")
                if kind in ("started", "done", "resident"):
                    self.refresh_instances()
                return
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
                    self.refresh_map()
            elif kind == "error":
                self.say(name, f"! {ev.get('error')}")
            elif kind == "bus_held":
                self.say(name, f"✉ held from @{ev.get('sender')}: {ev.get('why')}")
            elif kind == "done":
                if ev.get("reply"):
                    self.last_reply[name] = ev["reply"]
                if ev.get("id") not in self.streamed and ev.get("reply"):
                    self.say(name, ev["reply"])
                self.streamed.discard(ev.get("id"))
                self.say(name, "")
                if name == self.selected:
                    self.refresh_map()  # rebuilds only if the page table changed
            if kind in ("started", "done", "error", "ready", "reincarnated", "bus_held", "bus_wake"):
                self.refresh_instances()
                self.refresh_perms()

        def write_mid(self, text: str) -> None:
            """Log doesn't wrap, so lines are wrapped here to the pane's width (and again on a resize)."""
            import textwrap
            mid = self.query_one("#mid", Log)
            width = max(20, (mid.size.width or 100) - 2)
            for para in str(text).split("\n"):
                for line in textwrap.wrap(para, width, replace_whitespace=False, drop_whitespace=False) or [""]:
                    mid.write_line(line)

        def on_resize(self, event) -> None:
            self.fit()
            if self.selected:
                self.select(self.selected)

        def action_yank(self) -> None:
            text = self.last_reply.get(self.selected or "")
            if text:
                self.copy_to_clipboard(text)
                self.notify(f"copied {self.selected}'s last reply ({len(text)} chars)")
            else:
                self.notify("no reply to copy yet", severity="warning")

        def action_yank_code(self) -> None:
            import re
            blocks = re.findall(r"```[^\n]*\n(.*?)```", self.last_reply.get(self.selected or "", ""), re.S)
            if blocks:
                self.copy_to_clipboard(blocks[-1].rstrip("\n"))
                self.notify("copied the last code block")
            else:
                self.notify("no code block in the last reply", severity="warning")

        def action_help(self) -> None:
            self.push_screen(Help())

        def action_leave_ask(self) -> None:
            if isinstance(self.focused, AskBox):
                self.query_one("#left", ListView).focus()
            else:
                self.query_one("#ask", AskBox).focus()

        def action_pick(self, step: int) -> None:
            if isinstance(self.focused, ListView):  # a list moves its own highlight
                return
            names = list(self.running)
            if names:
                i = names.index(self.selected) if self.selected in names else 0
                self.select(names[(i + step) % len(names)])

        def check_action(self, action: str, parameters) -> bool | None:
            if action in ("interrupt", "renew", "toggle", "map_recall", "map_loud", "map_fork") \
                    and self.selected in self.residents:
                return False  # watch-only
            if action in ("allow", "deny", "interrupt", "renew", "toggle", "map", "help", "quit", "yank", "turns",
                          "yank_code", "map_filter", "map_recall", "map_loud", "map_fork") \
                    and isinstance(self.focused, AskBox):
                return False
            return True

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

        def on_ask_box_sent(self, event: AskBox.Sent) -> None:
            text = event.text.strip()
            if not text or not self.selected:
                return
            if self.selected in self.residents:
                self.notify(f"{self.selected} is watch-only: talk to it where it lives", severity="warning")
                return
            self.say(self.selected, f"> {text}")
            self.ask(self.selected, text)

        @work(thread=True)
        def ask(self, name: str, text: str) -> None:
            try:
                s = cli.connect()
            except SystemExit as e:
                self.call_from_thread(self.say, name, f"! {e}")
                return
            s.sendall(wire.dumps({"op": "ask", "name": name, "text": text, **({"here": here} if here else {})}))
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

        def action_turns(self) -> None:
            if self.selected:
                self.push_screen(Turns(self.selected, request({"op": "turns", "name": self.selected, "n": 30})))

        def action_map(self) -> None:
            """m: hide the right column for a full-width stream, or bring it back (and refresh the map)."""
            right = self.query_one("#right")
            right.set_class(not right.has_class("hidden"), "hidden")
            if not right.has_class("hidden"):
                self.refresh_map(force=True)

        def fit(self) -> None:
            """At 160 columns or more the right column takes ~45%, keeping the stream at least 90 wide."""
            wide = self.size.width >= 160
            self.query_one("#right").set_class(wide, "wide")
            self.query_one("#center").styles.min_width = 90 if wide else 60

        # ---- the context map ----
        def refresh_map(self, force: bool = False) -> None:
            if not self.selected:
                return
            if self.selected in self.residents:
                self.query_one("#maphead", Static).update("a resident's context is its vessel's: no map here")
                self.query_one("#maptree", Tree).clear()
                self.query_one("#mapdetail", Static).update("")
                self.map_data, self.map_sig = {}, None
                return
            r = request({"op": "map", "name": self.selected})
            if not r.get("ok"):
                self.query_one("#maphead", Static).update(str(r.get("error") or "no map"))
                return
            m = {k: v for k, v in r.items() if k != "ok"}
            sig = self.selected + self.map_filter + mv.signature(m)
            if sig == self.map_sig and not force:
                return  # rebuild only when the page table changed
            self.map_data, self.map_sig = m, sig
            self.build_tree()

        def build_tree(self) -> None:
            name, m = self.selected, self.map_data
            tree = self.query_one("#maptree", Tree)
            if tree.cursor_node is not None and isinstance(tree.cursor_node.data, dict):
                h = tree.cursor_node.data.get("handle")
                if h:
                    self.cursor[name] = h
            opened = self.expanded.setdefault(name, set())
            self.query_one("#maphead", Static).update(mv.header(m, self.map_filter))
            tree.clear()
            if m.get("runs") or m.get("parts"):
                base = tree.root.add(mv.base_label(m), data={"kind": "base", "handle": "@base"},
                                     expand="@base" in opened)
                for g, ps in mv.groups(m):
                    gn = base.add(mv.group_label(g, ps), data={"kind": "group", "group": g, "parts": ps,
                                                               "handle": f"@base/{g}"}, expand=f"@base/{g}" in opened)
                    for p in ps:
                        gn.add_leaf(mv.part_label(p), data={"kind": "part", **p})
            target = None
            for run in mv.visible(m.get("runs") or [], self.map_filter):
                if run.get("loud"):
                    node = tree.root.add(mv.run_label(run), data={"kind": "run", **run}, allow_expand=False)
                else:
                    node = tree.root.add(mv.run_label(run), data={"kind": "run", **run},
                                         expand=run["handle"] in opened)
                    for it in run.get("items") or []:
                        node.add_leaf(mv.turn_label(it), data={"kind": "turn", **it, "handle": run["handle"]})
                if run["handle"] == self.cursor.get(name):
                    target = node
            def land():  # after layout: a node has no line to move to before then
                if target is not None:
                    tree.move_cursor(target)
                self.show_detail(tree.cursor_node)
            self.call_after_refresh(land)

        def show_detail(self, node) -> None:
            data = node.data if node is not None and isinstance(node.data, dict) else None
            kind = (data or {}).get("kind", "root")
            self.query_one("#mapdetail", Static).update(mv.detail(kind, data, self.map_data))

        def on_tree_node_highlighted(self, event) -> None:
            self.show_detail(event.node)

        def on_tree_node_expanded(self, event) -> None:
            if isinstance(event.node.data, dict) and event.node.data.get("handle"):
                self.expanded.setdefault(self.selected, set()).add(event.node.data["handle"])

        def on_tree_node_collapsed(self, event) -> None:
            if isinstance(event.node.data, dict) and event.node.data.get("handle"):
                self.expanded.setdefault(self.selected, set()).discard(event.node.data["handle"])


        def _run(self) -> dict | None:
            node = self.query_one("#maptree", Tree).cursor_node
            data = node.data if node is not None and isinstance(node.data, dict) else {}
            if str(data.get("handle", "")).startswith("@base"):
                return None
            if data.get("kind") == "turn":
                return next((r for r in self.map_data.get("runs") or [] if r["handle"] == data["handle"]), None)
            return data if data.get("kind") == "run" else None

        def action_map_filter(self) -> None:
            self.map_filter = mv.FILTERS[(mv.FILTERS.index(self.map_filter) + 1) % len(mv.FILTERS)]
            self.map_sig = None
            self.build_tree()

        def action_map_recall(self) -> None:
            run = self._run()
            if not run:
                return self.notify("pick a run in the map first", severity="warning")
            if run.get("loud"):
                return self.notify("a loud run loads only if Kohl raises it, in their own words", severity="warning")
            r = request({"op": "recall", "name": self.selected, "handle": run["handle"]})
            self.notify(f"recalling {run['handle']}" if r.get("ok") else str(r.get("error")))

        def action_map_loud(self) -> None:
            run = self._run()
            if run and not run.get("loud"):
                r = request({"op": "loud", "name": self.selected, "handle": run["handle"]})
                self.notify(f"{run['handle']} marked loud" if r.get("ok") else str(r.get("error")))
                self.refresh_map(force=True)

        def action_map_fork(self) -> None:
            run = self._run()
            if not run:
                return self.notify("pick a run in the map first", severity="warning")
            name, h = self.selected, run["handle"]

            def go(yes):
                if yes:
                    r = request({"op": "fork_before", "name": name, "handle": h})
                    self.notify(f"{name} continues from before {h} on its next ask" if r.get("ok") else "not running")
            self.push_screen(Confirm(f"Reincarnate {name} from just before {h}? That run and everything after it "
                                     "become pages (recallable by handle)."), go)

    return Cockpit()


def run() -> int:
    make_app().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
