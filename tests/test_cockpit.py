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
