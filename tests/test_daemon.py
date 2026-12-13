"""pandemoniumd with a fake worker (no SDK, no model): asks, the permission queue, restarts, the socket."""

import asyncio
import io
import json
import os
import stat
import sys
import textwrap

import pytest

from pandemonium import cli, daemon, registry, wire

FAKE = textwrap.dedent('''
    import json, sys, uuid
    out = lambda **e: (sys.stdout.write(json.dumps(e) + "\\n"), sys.stdout.flush())
    out(ev="ready", sid=None)
    waiting = {}
    for line in sys.stdin:
        m = json.loads(line)
        if m["op"] == "ask":
            t = m["text"]
            out(ev="started", id=m["id"])
            if t == "crash":
                sys.exit(3)
            if t.startswith("tool"):
                pid = uuid.uuid4().hex[:6]
                waiting[pid] = m["id"]
                out(ev="perm", pid=pid, id=m["id"], tool="Bash", input={"command": "ls"})
                continue
            out(ev="done", id=m["id"], reply="echo: " + t, sid="sess-1")
        elif m["op"] == "perm_answer":
            aid = waiting.pop(m["pid"])
            out(ev="done", id=aid, reply="allowed" if m["allow"] else "denied", sid="sess-1")
''')


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PANDEMONIUM_RUNTIME", str(tmp_path / "run"))
    monkeypatch.setenv("PANDEMONIUM_CONFIG", str(tmp_path / "cfg"))
    monkeypatch.setenv("PANDEMONIUM_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    (tmp_path / "cfg" / "instances").mkdir(parents=True)
    (tmp_path / "cfg" / "instances" / "imp.json").write_text(json.dumps({"cwd": str(tmp_path)}))
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE)
    monkeypatch.setattr(daemon, "BACKOFF", (0.05,))
    return [sys.executable, str(fake)]


async def up(cmd):
    sup = daemon.Supervisor(worker_cmd=cmd)
    task = asyncio.create_task(sup.serve())
    for _ in range(100):
        if wire.socket_path().exists():
            break
        await asyncio.sleep(0.02)
    return sup, task


async def down(sup, task):
    for inst in sup.instances.values():
        await inst.stop()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def run(coro):
    return asyncio.run(coro)


def test_ask_starts_the_instance_and_returns_the_reply_and_saves_the_session(env):
    async def go():
        sup, task = await up(env)
        try:
            buf = io.StringIO()
            code = await asyncio.to_thread(cli.ask, "imp", "hello there", buf, False)
            assert code == 0 and buf.getvalue().strip() == "echo: hello there"
            assert registry.state("imp")["sid"] == "sess-1"
            ls = await asyncio.to_thread(cli.one, {"op": "ls"})
            assert ls["instances"][0]["running"] and ls["instances"][0]["queued"] == 0
        finally:
            await down(sup, task)
    run(go())


def test_a_tool_call_waits_for_a_person_and_their_answer_goes_through(env):
    async def go():
        sup, task = await up(env)
        try:
            buf = io.StringIO()
            asking = asyncio.create_task(asyncio.to_thread(cli.ask, "imp", "tool please", buf, False))
            for _ in range(100):
                perms = (await asyncio.to_thread(cli.one, {"op": "perms"}))["perms"]
                if perms:
                    break
                await asyncio.sleep(0.02)
            assert perms[0]["tool"] == "Bash" and perms[0]["name"] == "imp"
            assert (await asyncio.to_thread(cli.one, {"op": "answer", "pid": perms[0]["pid"], "allow": True}))["ok"]
            assert await asking == 0 and buf.getvalue().strip() == "allowed"
        finally:
            await down(sup, task)
    run(go())


def test_nobody_answering_means_denied(env, monkeypatch):
    monkeypatch.setattr(daemon, "PERM_TIMEOUT", 0.2)

    async def go():
        sup, task = await up(env)
        try:
            buf = io.StringIO()
            assert await asyncio.to_thread(cli.ask, "imp", "tool please", buf, False) == 0
            assert buf.getvalue().strip() == "denied"
        finally:
            await down(sup, task)
    run(go())


def test_a_crashed_instance_ends_its_ask_and_comes_back(env):
    async def go():
        sup, task = await up(env)
        try:
            assert await asyncio.to_thread(cli.ask, "imp", "crash", io.StringIO(), False) == 1
            for _ in range(100):
                ls = (await asyncio.to_thread(cli.one, {"op": "ls"}))["instances"][0]
                if ls["running"] and ls["restarts"] == 1:
                    break
                await asyncio.sleep(0.05)
            assert ls["restarts"] == 1 and ls["running"]
            buf = io.StringIO()
            assert await asyncio.to_thread(cli.ask, "imp", "still here?", buf, False) == 0
            assert buf.getvalue().strip() == "echo: still here?"
        finally:
            await down(sup, task)
    run(go())


def test_the_socket_is_this_users_only_and_workers_never_get_the_api_key(env):
    async def go():
        sup, task = await up(env)
        try:
            assert stat.S_IMODE(os.stat(wire.socket_path()).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(wire.socket_path().parent).st_mode) == 0o700
            assert "ANTHROPIC_API_KEY" not in sup.worker_env()
        finally:
            await down(sup, task)
    run(go())


def test_unknown_instances_and_bad_names_are_refused(env):
    async def go():
        sup, task = await up(env)
        try:
            r = await asyncio.to_thread(cli.one, {"op": "start", "name": "nobody"})
            assert not r["ok"] and "no instance named" in r["error"]
            r = await asyncio.to_thread(cli.one, {"op": "start", "name": "../etc"})
            assert not r["ok"]
        finally:
            await down(sup, task)
    run(go())


def test_the_log_keeps_no_message_text(env):
    async def go():
        sup, task = await up(env)
        try:
            await asyncio.to_thread(cli.ask, "imp", "a-secret-sentence", io.StringIO(), False)
        finally:
            await down(sup, task)
    run(go())
    text = (wire.state_dir() / "pandemoniumd.log.jsonl").read_text()
    assert "a-secret-sentence" not in text and '"op": "ask"' in text


def test_a_changed_persona_starts_a_new_session_instead_of_resuming(env, tmp_path):
    inst = tmp_path / "cfg" / "instances"
    (inst / "imp.json").write_text(json.dumps({"cwd": str(tmp_path), "persona": "p.md"}))
    (inst / "p.md").write_text("you are imp")
    spec = registry.load("imp")
    registry.save_state("imp", sid="old-session", persona_hash=spec["persona_hash"])
    assert registry.load("imp")["sid"] == "old-session"
    (inst / "p.md").write_text("you are imp, and nobody is watching your screen")
    spec = registry.load("imp")
    assert "sid" not in spec and spec["previous_sid"] == "old-session"


def test_state_from_before_the_hash_resumes(env):
    registry.save_state("imp", sid="legacy")
    assert registry.load("imp")["sid"] == "legacy"


def test_an_open_watch_does_not_stall_shutdown(env):
    async def go():
        sup, task = await up(env)
        r, w = await asyncio.open_unix_connection(str(wire.socket_path()))
        w.write(wire.dumps({"op": "watch"}))
        assert wire.loads(await r.readline()) == {"ok": True}
        await asyncio.wait_for(down(sup, task), 3)
    run(go())


def test_a_process_inside_an_instance_cannot_answer_the_queue(env):
    async def go():
        sup, task = await up(env)
        try:
            buf = io.StringIO()
            assert await asyncio.to_thread(cli.ask, "imp", "hi", buf, False) == 0
            me = os.getpid()
            sup.instances["imp"].proc.pid  # running
            assert sup.worker_of(me) is None
            assert sup.worker_of(sup.instances["imp"].proc.pid) == "imp"
            # a grandchild of the worker counts too: pretend our own pid's parent chain reaches it
            real = sup.worker_of
            sup.worker_of = lambda pid: "imp"
            r = await asyncio.to_thread(cli.one, {"op": "answer", "pid": "x", "allow": True})
            assert r == {"ok": False, "error": "refused: this request comes from inside an instance"}
            assert (await asyncio.to_thread(cli.one, {"op": "ls"}))["ok"]
            sup.worker_of = real
        finally:
            await down(sup, task)
    run(go())
