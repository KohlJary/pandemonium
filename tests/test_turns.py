"""Select a turn: remembered / used / did, for a familiar (its own traces) and a resident (its vessel's columns)."""

import asyncio
import threading

from test_daemon import env, run  # noqa: F401  (fixture)
from test_residents import TOKEN, Vessel, add_resident, down, up_watching, vessel  # noqa: F401

from pandemonium import cli, cockpit, trace, turns

REASON = "redacted by the daemon's policy: research"
# What the vessel's turn_columns.columns() returns for a research-posture reader (tools withheld).
RESIDENT_TURN = {
    "schema": "house.turn-columns/1", "agent": "wren", "turn": "sess-1", "kind": "session", "trigger": "wake_me",
    "started_at": "2026-12-20T09:00:00", "ended_at": "2026-12-20T09:02:00", "level": "full",
    "remembered": {"sections": [{"section": "journal", "items": [{"source": "journal", "id": "2026-12-19",
                                                                  "hash": "ab", "chars": 900}]}],
                   "cut": [], "items": 1, "withheld": REASON},
    "used": {"computed": False, "marks": [], "why": "not computed: waits on the daemon's yes"},
    "did": {"actions": [{"step": 1, "name": "save_note", "kind": "write",
                         "input": {"hash": "cd", "chars": 120, "redacted": REASON},
                         "result": {"hash": "ef", "chars": 10, "redacted": REASON}, "error": None}],
            "counts": {"message": 0, "write": 1, "tool": 0}, "status": "completed", "reason": None,
            "reply": "Noted.", "withheld": {"tools": REASON}},
}
SEALED = {**RESIDENT_TURN, "turn": "sess-2", "level": "exists",
          "remembered": {"withheld": "withheld: the daemon's rules show only that this session happened"},
          "used": {"computed": False, "withheld": "withheld: the daemon's rules show only that this session happened"},
          "did": {"withheld": "withheld: the daemon's rules show only that this session happened"}}


def familiar_trace(text="fix the test", reply="done"):
    b = trace.Builder("imp", "a1", text)
    b.feed({"ev": "text", "text": "Looking."})
    b.feed({"ev": "tool", "tool": "Read", "input": "tests/x.py"})
    b.feed({"ev": "tool", "tool": "Edit", "input": "tests/x.py"})
    b.feed({"ev": "tool", "tool": "mcp__babelr__send_dm", "input": "@kohl"})
    b.end({"ev": "done", "reply": reply})
    return b.finish({"usage": {"memoryFiles": [{"path": "/home/x/CLAUDE.md", "tokens": 1200}],
                               "totalTokens": 5000, "maxTokens": 200000}})


def test_a_familiars_turn_in_three_columns(env):  # noqa: F811
    c = turns.familiar_columns(familiar_trace())
    assert c["schema"] == "house.turn-columns/1" and c["source"] == "pandemonium"
    assert [(a["name"], a["kind"]) for a in c["did"]["actions"]] == [
        ("Read", "tool"), ("Edit", "write"), ("mcp__babelr__send_dm", "message")]
    assert c["did"]["counts"] == {"message": 1, "write": 1, "tool": 1} and c["did"]["reply"] == "done"
    assert c["remembered"]["sections"][0]["items"] == [{"source": "file", "id": "/home/x/CLAUDE.md"}]
    assert c["used"]["computed"] is False and "not computed" in c["used"]["why"]


def test_a_familiars_turns_come_newest_first_from_its_saved_traces(env):  # noqa: F811
    for i in range(3):
        trace.save(familiar_trace(text=f"ask {i}"))
    got = turns.familiar("imp", limit=2)
    assert [t["input"]["text"] for t in got] == ["ask 2", "ask 1"]
    assert turns.familiar("nobody") == []


def test_the_turns_op_for_a_familiar_and_a_resident(env, vessel):  # noqa: F811
    add_resident("wren", vessel.url, viewer="auditor:sam")
    vessel.columns = [RESIDENT_TURN, SEALED]
    trace.save(familiar_trace())

    async def go():
        sup, task, _ = await up_watching()
        try:
            mine = await asyncio.to_thread(cli.one, {"op": "turns", "name": "imp"})
            theirs = await asyncio.to_thread(cli.one, {"op": "turns", "name": "wren", "n": 5})
            return mine, theirs
        finally:
            await down(sup, task)

    mine, theirs = run(go())
    assert mine["ok"] and len(mine["turns"]) == 1 and mine["turns"][0]["did"]["counts"]["write"] == 1
    assert theirs["ok"] and theirs["resident"] and [t["turn"] for t in theirs["turns"]] == ["sess-1", "sess-2"]
    assert vessel.seen_columns[0]["viewer"] == "auditor:sam" and vessel.seen_columns[0]["limit"] == "5"


def test_a_resident_the_token_doesnt_open_says_why(env, vessel):  # noqa: F811
    add_resident("wren", vessel.url, token="wrong")

    async def go():
        sup, task, _ = await up_watching()
        try:
            return await asyncio.to_thread(cli.one, {"op": "turns", "name": "wren"})
        finally:
            await down(sup, task)

    r = run(go())
    assert r["ok"] is False and "401" in r["error"] and "wrong" not in r["error"]


def test_withheld_columns_show_the_daemons_reason():
    did = turns.did_text(RESIDENT_TURN)
    assert f"✎ save_note [withheld: 120 chars · {REASON}]" in did
    assert f"[tools: {REASON}]" in did and "■ completed" in did and "Noted." in did
    assert f"[retrieved text {REASON}]" in turns.remembered_text(RESIDENT_TURN)
    assert "journal 2026-12-19" in turns.remembered_text(RESIDENT_TURN)
    for fn in (turns.remembered_text, turns.used_text, turns.did_text):
        assert fn(SEALED) == "[withheld: the daemon's rules show only that this session happened]"
    assert turns.label(SEALED).endswith("withheld")


def test_t_opens_the_turn_view_in_the_cockpit(env, vessel):  # noqa: F811
    add_resident("wren", vessel.url)
    vessel.columns = [RESIDENT_TURN, SEALED]
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    sup, task, _ = asyncio.run_coroutine_threadsafe(up_watching(), loop).result(10)

    async def go():
        app = cockpit.make_app()
        async with app.run_test(size=(180, 50)) as pilot:
            await pilot.pause(0.3)
            app.select("wren")
            await pilot.press("escape", "t")
            await pilot.pause(0.3)
            assert type(app.screen).__name__ == "Turns"
            did = str(app.screen.query_one("#col-did").render())
            assert "save_note" in did and REASON in did
            await pilot.press("down")
            await pilot.pause(0.2)
            assert "only that this session happened" in str(app.screen.query_one("#col-did").render())
            await pilot.press("escape")
            assert type(app.screen).__name__ != "Turns"
            await app.action_quit()

    try:
        asyncio.run(go())
    finally:
        asyncio.run_coroutine_threadsafe(down(sup, task), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


def test_used_shows_each_mark_where_it_was_and_never_says_unused():
    t = {"used": {"computed": True, "label": "Drew on (by wording)", "hidden_marks": 1,
                  "unmarked": "no sign in the output (paraphrase isn't caught)",
                  "marks": [{"source": "memory", "id": "m1", "method": "overlap",
                             "overlap": {"where": ["step:1", "tool:write_file"], "longest_run_words": 9}}]}}
    out = turns.used_text(t)
    assert out.splitlines()[0] == "Drew on (by wording)"
    assert "memory m1 (overlap, 9 words: step:1, tool:write_file)" in out
    assert "1 more, in tool input withheld" in out and "unused" not in out
    empty = turns.used_text({"used": {"computed": True, "marks": []}})
    assert "nothing marked" in empty and "no sign in the output" in empty
    assert turns.used_text({"used": {"computed": False, "why": "not computed: lever off"}}) == "not computed: lever off"
