"""The cockpit against a real supervisor with the fake worker: it lists, asks, and answers the queue."""

import asyncio
import threading

from test_daemon import env, up, down  # noqa: F401  (fixture)

from pandemonium import cockpit


def test_cockpit_lists_asks_and_clears_the_permission_queue(env):  # noqa: F811
    # The supervisor gets its own loop and thread, as it has its own process in life: the cockpit's
    # requests block, and on a shared loop they'd wait on themselves.
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    sup, task = asyncio.run_coroutine_threadsafe(up(env), loop).result(10)

    async def go():
        app = cockpit.make_app()
        try:
            async with app.run_test() as pilot:
                await pilot.pause(0.3)
                assert app.selected == "imp"
                assert "imp is stopped" in app.query_one("#mid").lines[0]
                await pilot.press("escape", "question_mark")
                assert type(app.screen).__name__ == "Help"
                await pilot.press("escape")
                await pilot.press("escape")  # back into the ask box

                async def until(cond):
                    for _ in range(100):
                        if cond():
                            return True
                        await pilot.pause(0.05)
                    return False

                await pilot.press(*"hello")
                await pilot.press("enter")
                assert await until(lambda: "echo: hello" in app.logs["imp"])
                assert "> hello" in app.logs["imp"]

                await pilot.press(*"tool", "ctrl+j", *"please")
                assert app.query_one("#ask").text == "tool\nplease"
                await pilot.press("enter")
                assert app.query_one("#ask").text == ""
                assert await until(lambda: len(app.perms) == 1)
                # letters typed into the ask box never fire the keys: "dress" doesn't deny, start or stop
                assert app.focused is app.query_one("#ask")
                await pilot.press(*"dress")
                await pilot.pause(0.2)
                assert app.query_one("#ask").text == "dress" and len(app.perms) == 1
                app.query_one("#ask").clear()
                await pilot.press("escape")
                assert app.focused is app.query_one("#left")
                await pilot.press("a")
                assert await until(lambda: "allowed" in app.logs["imp"])
                assert await until(lambda: app.perms == [])
                assert any(line.startswith("✓ allowed Bash") for line in app.logs["imp"])
                copied = []
                app.copy_to_clipboard = copied.append
                await pilot.press("y")
                assert copied == ["allowed"]
                app.exit()
        finally:
            asyncio.run_coroutine_threadsafe(down(sup, task), loop).result(10)
    asyncio.run(go())
    loop.call_soon_threadsafe(loop.stop)


def test_history_shows_the_last_turns_and_hides_loud_ones(env, tmp_path, monkeypatch):  # noqa: F811
    import json
    from pandemonium import daemon, pane, registry
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    spec = json.loads((tmp_path / "cfg" / "instances" / "imp.json").read_text())
    spec["page_config"] = {"loud_cues": ["zebra"]}
    (tmp_path / "cfg" / "instances" / "imp.json").write_text(json.dumps(spec))
    path = pane.transcript_path(spec["cwd"], "s1")
    path.parent.mkdir(parents=True)

    def user(text, ts):
        return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}

    def bot(text, ts):
        return {"type": "assistant", "timestamp": ts, "message": {"content": [{"type": "text", "text": text}]}}
    rows = [user("hello imp", "2026-12-13T01:00:00Z"), bot("hi there", "2026-12-13T01:00:05Z"),
            user("about the zebra thing, privately", "2026-12-13T05:00:00Z"), bot("noted", "2026-12-13T05:00:05Z")]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    class Inst:
        name, sid = "imp", "s1"
    out = daemon.history(Inst())
    assert out[0] == {"user": "hello imp", "reply": "hi there"}
    assert list(out[1]) == ["loud"] and "zebra" not in json.dumps(out)


def test_map_op_never_carries_a_loud_runs_text(env, tmp_path, monkeypatch):  # noqa: F811
    import json
    from pandemonium import daemon, pane
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    spec = json.loads((tmp_path / "cfg" / "instances" / "imp.json").read_text())
    spec["page_config"] = {"loud_cues": ["zebra"]}
    (tmp_path / "cfg" / "instances" / "imp.json").write_text(json.dumps(spec))
    path = pane.transcript_path(spec["cwd"], "s1")
    path.parent.mkdir(parents=True)
    rows = [{"type": "user", "timestamp": "2026-12-13T01:00:00Z", "message": {"content": "hello imp"}},
            {"type": "assistant", "timestamp": "2026-12-13T01:00:05Z", "message": {"content": [
                {"type": "text", "text": "hi"}], "usage": {"input_tokens": 5000}}},
            {"type": "user", "timestamp": "2026-12-13T05:00:00Z", "message": {"content": "the zebra, privately"}},
            {"type": "assistant", "timestamp": "2026-12-13T05:00:05Z", "message": {"content": [
                {"type": "text", "text": "ok"}], "usage": {"input_tokens": 5400}}}]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    class Inst:
        name, sid = "imp", "s1"
    m = daemon.page_map(Inst())
    assert [r["loud"] for r in m["runs"]] == [False, True]
    assert m["runs"][0]["title"] == "hello imp"
    assert "zebra" not in json.dumps(m)
    try:
        daemon.recall_text(Inst(), m["runs"][1]["handle"])
        assert False, "a loud run must not be recallable"
    except ValueError:
        pass


def test_the_tree_keeps_expand_state_and_cursor_across_rebuilds(env, monkeypatch):  # noqa: F811
    from test_mapview import M
    from pandemonium import cockpit as ck
    monkeypatch.setattr(ck, "request", lambda req: {"ok": True, **M} if req.get("op") == "map" else {"ok": False})

    async def go():
        app = ck.make_app()
        async with app.run_test(size=(160, 40)) as pilot:
            app.selected = "imp"
            app.refresh_map(force=True)
            await pilot.pause()
            tree = app.query_one("#maptree")
            runs = [n for n in tree.root.children if n.data.get("kind") == "run"]
            assert len(runs) == 2 and not runs[1].allow_expand        # the loud run can't open
            assert len(runs[1].children) == 0                             # and has no turns under it
            runs[0].expand()
            await pilot.pause()
            tree.move_cursor(runs[0])
            await pilot.pause()
            app.refresh_map(force=True)                                 # a rebuild
            await pilot.pause()
            again = [n for n in tree.root.children if n.data.get("kind") == "run"]
            assert again[0].is_expanded and tree.cursor_node.data["handle"] == "abcdef12:0-1"
            app.exit()
    asyncio.run(go())


def test_switching_instances_never_hides_the_right_column(env, monkeypatch):  # noqa: F811
    from test_mapview import M
    from pandemonium import cockpit as ck
    monkeypatch.setattr(ck, "request", lambda req: {"ok": True, **M} if req.get("op") == "map" else {"ok": False})

    async def go():
        app = ck.make_app()
        async with app.run_test(size=(192, 50)) as pilot:
            right = app.query_one("#right")
            for name in ("imp", "daedalus", "robokohl"):
                app.select(name)
                await pilot.pause()
                assert not right.has_class("hidden"), name
            app.query_one("#maptree").focus()
            await pilot.press("m")
            assert right.has_class("hidden")
            app.select("imp")
            await pilot.pause()
            assert right.has_class("hidden")                          # and a switch doesn't bring it back either
            app.exit()
    asyncio.run(go())
