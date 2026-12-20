"""Residents: daemon-core daemons followed, never run. A stand-in vessel serves /record/traces/live over real HTTP."""

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from test_daemon import down as _down, env, run, up  # noqa: F401  (fixture)

from pandemonium import cockpit, residents, wire

TOKEN = "rec-token-not-real-123"


class Vessel:
    """Answers GET /record/traces/live like the vessel: 401 without the token, then whatever's queued."""

    def __init__(self):
        self.answers = []  # dicts, popped one per poll; when empty: `default`, or no events at the same head
        self.default = None
        self.columns = []  # what /record/traces/columns returns as "turns"
        self.seen_columns = []
        self.head = 0
        self.seen = []  # (after, wait, viewer) per poll
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if u.path not in ("/record/traces/live", "/record/traces/columns"):
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"detail": "A record token is required"}')
                    return
                if u.path == "/record/traces/columns":
                    me.seen_columns.append(q)
                    body = json.dumps({"schema": "house.turn-columns/1", "turns": me.columns}).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                me.seen.append((int(q["after"]), float(q["wait"]), q["viewer"]))
                out = me.answers.pop(0) if me.answers else (me.default or {"events": [], "head": me.head})
                if "head" in out:
                    me.head = out["head"]
                body = json.dumps({"daemon": "wren", "level": "full", "viewer": q["viewer"], **out}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def vessel():
    v = Vessel()
    yield v
    v.close()


async def down(sup, task):
    for f in sup.residents.values():
        await f.stop()
    await _down(sup, task)


def add_resident(name, url, token=TOKEN, mode=0o600, **kw):
    d = wire.config_dir() / "residents"
    d.mkdir(parents=True, exist_ok=True)
    tf = d / f"{name}.token"
    tf.write_text(token + "\n")
    os.chmod(tf, mode)
    (d / f"{name}.json").write_text(json.dumps({"url": url, "token_file": f"{name}.token", **kw}))


def ev(seq, what, **kw):
    return {"seq": seq, "ev": what, "id": "sess-9", **kw}


# ---- config ---------------------------------------------------------------------------------------------------

def test_a_token_others_can_read_is_refused(env, vessel):  # noqa: F811
    add_resident("wren", vessel.url, mode=0o644)
    spec = residents.load("wren")
    with pytest.raises(PermissionError, match="chmod 600"):
        residents.token(spec["token_file"])
    os.chmod(spec["token_file"], 0o600)
    assert residents.token(spec["token_file"]) == TOKEN


@pytest.mark.parametrize("bad", [{"url": "file:///etc/passwd"}, {"url": "localhost:8000"},
                                 {"viewer": "public"}, {"viewer": "auditor:*"}, {"token_file": ""}])
def test_bad_configs_are_refused(env, bad):  # noqa: F811
    add_resident("wren", "http://127.0.0.1:1")
    p = wire.config_dir() / "residents" / "wren.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), **bad}))
    with pytest.raises(ValueError):
        residents.load("wren")


# ---- following ------------------------------------------------------------------------------------------------

async def up_watching():
    """The supervisor with a watcher attached before it starts, so no early event is missed."""
    from pandemonium import daemon
    sup = daemon.Supervisor(worker_cmd=[])
    q = asyncio.Queue()
    sup.watchers.add(q)
    task = asyncio.create_task(sup.serve())
    for _ in range(100):
        if wire.socket_path().exists():
            break
        await asyncio.sleep(0.02)
    return sup, task, q


async def collect(sup, until, timeout=5.0, q=None):
    if q is None:
        q = asyncio.Queue()
    sup.watchers.add(q)
    got = []
    try:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not until(got) and loop.time() < end:
            try:
                got.append(await asyncio.wait_for(q.get(), max(0.01, end - loop.time())))
            except asyncio.TimeoutError:
                break
    finally:
        sup.watchers.discard(q)
    return got


def test_its_sessions_stream_under_its_name_from_now_on(env, vessel, monkeypatch):  # noqa: F811
    monkeypatch.setattr(residents, "WAIT", 0.05)
    add_resident("wren", vessel.url, viewer="auditor:sam")
    vessel.answers = [
        {"events": [ev(1, "text", text="old, from before we connected")], "head": 1},  # the catch-up: not replayed
        {"events": [ev(2, "started", kind="session", session_type="reflection", trigger="wake_me"),
                    ev(3, "text", text="Looking at yesterday's note."),
                    ev(4, "tool", tool="read_journal", input={"date": "2026-12-19"}),
                    ev(5, "tool_result", tool="read_journal", result={"hash": "ab12", "chars": 812,
                                                                      "redacted": "redacted by the daemon's policy: private"})],
         "head": 5},
        {"events": [ev(6, "done", reply="Done for now.", status="completed"),
                    ev(7, "trace", trace={"schema": "house.turn-trace/1"})], "head": 7},
    ]

    async def go():
        sup, task, q = await up_watching()
        try:
            got = await collect(sup, lambda g: any(e.get("ev") == "trace" for e in g), q=q)
            ls = await asyncio.to_thread(lambda: __import__("pandemonium.cli", fromlist=["one"]).one({"op": "ls"}))
            return got, ls, sup
        finally:
            await down(sup, task)

    got, ls, sup = run(go())
    kinds = [e["ev"] for e in got if e.get("name") == "wren"]
    assert kinds[0] == "resident" and got[0]["connected"] and got[0]["open"]
    assert kinds[1:] == ["started", "text", "tool", "tool_result", "done", "trace"]
    assert all(e.get("resident") for e in got)
    assert not any("old, from before" in json.dumps(e) for e in got)
    assert vessel.seen[0][1] == 0  # the first poll only finds where "now" is
    assert {s[2] for s in vessel.seen} == {"auditor:sam"}
    assert [s[0] for s in vessel.seen[:3]] == [0, 1, 5]
    wren = next(i for i in ls["instances"] if i["name"] == "wren")
    assert wren["resident"] and wren["running"] and wren["viewer"] == "auditor:sam"


def test_watch_only_nothing_is_asked_or_run(env, vessel):  # noqa: F811
    add_resident("wren", vessel.url)

    async def go():
        sup, task = await up([])
        try:
            from pandemonium import cli
            out = {}
            for op in ("ask", "start", "stop", "interrupt", "renew", "history", "map"):
                out[op] = await asyncio.to_thread(cli.one, {"op": op, "name": "wren", "text": "hi"})
            return out
        finally:
            await down(sup, task)

    for op, r in run(go()).items():
        assert r["ok"] is False and "watch-only" in r["error"], op


def test_a_bad_token_says_why_and_never_leaks_it(env, vessel, monkeypatch):  # noqa: F811
    monkeypatch.setattr(residents, "BACKOFF", (0.05,))
    add_resident("wren", vessel.url, token="wrong-token-xyz")

    async def go():
        sup, task, q = await up_watching()
        try:
            return await collect(sup, lambda g: any(e.get("ev") == "resident" for e in g), q=q), sup.residents["wren"]
        finally:
            await down(sup, task)

    got, f = run(go())
    r = next(e for e in got if e.get("ev") == "resident")
    assert r["connected"] is False and "401" in r["why"]
    assert "wrong-token" not in json.dumps(got) and f.info()["running"] is False
    log = (wire.state_dir() / "pandemoniumd.log.jsonl")
    if log.exists():
        assert "wrong-token" not in log.read_text()


def test_closed_traces_say_so_and_stream_nothing(env, vessel, monkeypatch):  # noqa: F811
    monkeypatch.setattr(residents, "CLOSED_RECHECK", 0.05)
    add_resident("wren", vessel.url)
    vessel.default = {"events": [], "head": 0, "note": "Her traces aren't open to this reader."}

    async def go():
        sup, task, q = await up_watching()
        try:
            return await collect(sup, lambda g: any(e.get("ev") == "resident" for e in g), q=q)
        finally:
            await down(sup, task)

    r = next(e for e in run(go()) if e.get("ev") == "resident")
    assert r["connected"] and r["open"] is False and "aren't open" in r["why"]


def test_a_name_an_instance_has_stays_the_instance(env, vessel):  # noqa: F811
    add_resident("imp", vessel.url)  # test_daemon's env already has an instance named imp

    async def go():
        sup, task = await up([])
        try:
            return dict(sup.residents)
        finally:
            await down(sup, task)

    assert run(go()) == {}


# ---- how the cockpit shows it ---------------------------------------------------------------------------------

def test_withheld_parts_show_their_size_and_why():
    line = residents.line({"ev": "tool_result", "result": {"hash": "ab", "chars": 812,
                                                          "redacted": "redacted by the daemon's policy: private"}})
    assert line == "  ↳ [withheld: 812 chars · redacted by the daemon's policy: private]"
    ids = residents.line({"ev": "text", "text": "", "text_digest": {"hash": "cd", "chars": 40}})
    assert ids == "[withheld: 40 chars · withheld at this reader's level]"
    assert residents.line({"ev": "trace", "trace": {}}) is None


def test_the_cockpit_shows_a_resident_watch_only(env, vessel, monkeypatch):  # noqa: F811
    monkeypatch.setattr(residents, "WAIT", 0.05)
    add_resident("wren", vessel.url)
    session = {"events": [ev(1, "started", kind="session", session_type="research"),
                          ev(2, "text", text="Reading about tide pools."),
                          ev(3, "done", reply="Wrote it up.", status="completed")], "head": 3}
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    sup, task = asyncio.run_coroutine_threadsafe(up([]), loop).result(10)

    async def go():
        app = cockpit.make_app()
        async with app.run_test(size=(160, 40)) as pilot:
            await pilot.pause(0.3)  # the cockpit's watch is connected: now the session happens
            vessel.answers.append(session)
            for _ in range(100):
                if "■ ended [completed] Wrote it up." in app.logs.get("wren", []):
                    break
                await pilot.pause(0.05)
            assert "wren" in app.residents
            app.select("wren")
            await pilot.pause(0.1)
            lines = app.logs["wren"]
            assert "Reading about tide pools." in lines and any(line.startswith("▶ research began") for line in lines)
            assert app.query_one("#ask").border_title == "watching wren"
            assert not app.check_action("interrupt", ()) and not app.check_action("toggle", ())
            await pilot.press(*"hi", "enter")
            await pilot.pause(0.1)
            assert "> hi" not in app.logs["wren"]  # never sent
            await app.action_quit()

    try:
        asyncio.run(go())
    finally:
        asyncio.run_coroutine_threadsafe(down(sup, task), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
