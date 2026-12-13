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
                assert "imp is stopped" in str(app.query_one("#mid").lines[0].text)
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

                app.query_one("#ask").value = "hello"
                await pilot.press("enter")
                assert await until(lambda: "echo: hello" in app.logs["imp"])
                assert "> hello" in app.logs["imp"]

                app.query_one("#ask").value = "tool please"
                await pilot.press("enter")
                assert await until(lambda: len(app.perms) == 1)
                # letters typed into the ask box never fire the keys: "dress" doesn't deny, start or stop
                assert app.focused is app.query_one("#ask")
                await pilot.press(*"dress")
                await pilot.pause(0.2)
                assert app.query_one("#ask").value == "dress" and len(app.perms) == 1
                app.query_one("#ask").value = ""
                await pilot.press("escape")
                assert app.focused is app.query_one("#left")
                await pilot.press("a")
                assert await until(lambda: "allowed" in app.logs["imp"])
                assert await until(lambda: app.perms == [])
                assert any(line.startswith("✓ allowed Bash") for line in app.logs["imp"])
                app.exit()
        finally:
            asyncio.run_coroutine_threadsafe(down(sup, task), loop).result(10)
    asyncio.run(go())
    loop.call_soon_threadsafe(loop.stop)
