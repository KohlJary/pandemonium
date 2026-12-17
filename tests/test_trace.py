"""The house turn trace from Pandemonium's stream: the same shape as daemon-core's loop sessions
(cass-vessel backend/turn_trace.py), so Babelr renders both and analysis reads both. Fake worker, no model."""

import asyncio
import io
import json
import os
import stat
import sys
import textwrap

import pytest

from pandemonium import cli, daemon, trace, wire

# The same constant as cass-vessel backend/turn_trace.py SCHEMA_SHA256: the two copies of the schema are one file.
SCHEMA_SHA256 = "25aef9631b2a5106ebe822492de512bc00fb1a4b8e7a2b0923844c3dc1f9d08d"

CONTEXT = {"init": {"model": "claude-opus-5-5", "tool_count": 30},
           "usage": {"totalTokens": 41000, "maxTokens": 200000,
                     "systemPromptSections": [{"name": "Claude Code system prompt", "tokens": 3000}],
                     "memoryFiles": [{"path": "/tmp/x/CLAUDE.md", "type": "Project", "tokens": 1200}],
                     "systemTools": [{"name": "Bash", "tokens": 900}, {"name": "Read", "tokens": 400}],
                     "mcpTools": [{"serverName": "babelr", "tokens": 300, "isLoaded": True},
                                  {"serverName": "gmail", "tokens": 500, "isLoaded": False}],
                     "skills": {"tokens": 700}, "agents": [{"name": "momus", "tokens": 100}]}}


def validate(t):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(t, trace.schema())


def test_the_schema_is_the_pinned_house_copy():
    assert trace.schema_sha256() == SCHEMA_SHA256, "change both copies (and both pins) together"
    assert trace.schema()["$id"] == trace.SCHEMA


def test_a_stream_folds_into_one_trace():
    b = trace.Builder("imp", "a1", "what's on the queue?", session="s0", model="claude-opus-5-5")
    for ev in ({"ev": "text", "text": "Looking."}, {"ev": "tool", "tool": "Read", "input": "queue.md"},
               {"ev": "tool", "tool": "Bash", "input": "ls"}, {"ev": "text", "text": "Three items."}):
        b.feed(ev)
    b.end({"ev": "done", "id": "a1", "reply": "Looking.\nThree items.", "sid": "s1"})
    t = b.finish(CONTEXT)
    validate(t)
    assert [(s["text"], [c["name"] for c in s["tool_calls"]]) for s in t["steps"]] == \
        [("Looking.", ["Read", "Bash"]), ("Three items.", [])]
    assert all(s["tool_results"] is None for s in t["steps"]), "the stream has no results: null, not empty"
    assert t["session"] == "s1" and t["end"]["status"] == "completed" and t["end"]["reply"].endswith("items.")
    assert t["input"]["text"] == "what's on the queue?" and t["input"]["chars"] == 20
    names = [s["section"] for s in t["context"]["sections"]]
    assert names == ["Claude Code system prompt", "CLAUDE.md", "built-in tools (2)", "mcp tools (1)", "skills", "agents"]
    assert t["context"]["sections"][1]["items"] == [{"source": "file", "id": "/tmp/x/CLAUDE.md"}]
    assert t["context"]["total_tokens"] == 41000 and t["tokens"]["input"] is None


def test_a_tool_before_any_text_gets_its_own_step_and_errors_end_it():
    b = trace.Builder("imp", "a2", None)
    b.feed({"ev": "tool", "tool": "Grep", "input": "x"})
    b.end({"ev": "error", "id": "a2", "error": "stopped by the kill switch", "killed": True})
    t = b.finish()
    validate(t)
    assert t["steps"][0]["text"] == "" and t["steps"][0]["tool_calls"][0]["name"] == "Grep"
    assert t["end"]["status"] == "interrupted" and t["input"] is None and t["context"]["sections"] == []


FAKE = textwrap.dedent('''
    import json, sys
    out = lambda **e: (sys.stdout.write(json.dumps(e) + "\\n"), sys.stdout.flush())
    out(ev="ready", sid=None)
    for line in sys.stdin:
        m = json.loads(line)
        if m["op"] == "ask":
            out(ev="started", id=m["id"])
            if m["text"] == "boom":
                out(ev="error", id=m["id"], error="RuntimeError: boom")
                continue
            out(ev="text", id=m["id"], text="On it.")
            out(ev="tool", id=m["id"], tool="Read", input="notes.md")
            out(ev="done", id=m["id"], reply="On it.", sid="sess-9")
            out(ev="context", id=m["id"], context=CONTEXT)
''').replace("CONTEXT", repr(CONTEXT))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PANDEMONIUM_RUNTIME", str(tmp_path / "run"))
    monkeypatch.setenv("PANDEMONIUM_CONFIG", str(tmp_path / "cfg"))
    monkeypatch.setenv("PANDEMONIUM_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    (tmp_path / "cfg" / "instances").mkdir(parents=True)
    (tmp_path / "cfg" / "instances" / "imp.json").write_text(json.dumps({"cwd": str(tmp_path), "model": "m-1"}))
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE)
    monkeypatch.setattr(daemon, "BACKOFF", (0.05,))
    return [sys.executable, str(fake)]


def test_the_supervisor_keeps_each_asks_trace_and_tells_the_watchers(env):
    async def go():
        sup = daemon.Supervisor(worker_cmd=env)
        task = asyncio.create_task(sup.serve())
        seen = asyncio.Queue()
        sup.watchers.add(seen)
        try:
            for _ in range(100):
                if wire.socket_path().exists():
                    break
                await asyncio.sleep(0.02)
            for text in ("read my notes", "boom"):
                await asyncio.to_thread(cli.ask, "imp", text, io.StringIO(), False)
            traces = []
            for _ in range(200):
                while not seen.empty():
                    ev = seen.get_nowait()
                    if ev.get("ev") == "trace":
                        traces.append(ev["trace"])
                if len(traces) == 2:
                    break
                await asyncio.sleep(0.02)
            return traces
        finally:
            for inst in sup.instances.values():
                await inst.stop()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    traces = asyncio.run(go())
    ok, boom = traces
    for t in traces:
        validate(t)
    assert ok["agent"] == "imp" and ok["model"] == "m-1" and ok["session"] == "sess-9"
    assert ok["input"]["text"] == "read my notes" and ok["steps"][0]["tool_calls"][0]["name"] == "Read"
    assert ok["context"]["sections"], "the context that followed done is in it"
    assert boom["end"] == {"status": "error", "reason": None, "error": "RuntimeError: boom", "reply": None}
    files = list((wire.state_dir() / "traces" / "imp").glob("*.jsonl"))
    assert len(files) == 1 and stat.S_IMODE(os.stat(files[0]).st_mode) == 0o600
    kept = [json.loads(line) for line in files[0].read_text().splitlines()]
    assert [k["turn"] for k in kept] == [ok["turn"], boom["turn"]]
