"""Headless smoke test for gotclaude: live usage fetch renders, waiting table fills, themes cycle. Run: python test_gotclaude.py"""
import asyncio
import tempfile
from pathlib import Path

import gotinfo

gotinfo.PREFS_DIR = Path(tempfile.mkdtemp())  # never touch the real saved prefs
import gotclaude


async def main():
    gotclaude._selftest()
    app = gotclaude.GotClaude()
    async with app.run_test(size=(140, 40)) as pilot:
        for _ in range(30):  # live fetch runs in a worker thread
            await pilot.pause(0.5)
            if app.usage:
                break
        assert app.usage, app.usage_err  # fresh fetch or the on-disk cache; a 429 alone is not a failure
        assert "5H SESSION" in str(app.query_one("#limits").render())
        assert app.query_one("#waiting").border_title.startswith("WAITING ON YOU")
        hits = []
        gotclaude.focus_session = lambda s: hits.append(s["sessionId"]) or "window"  # don't steal focus in tests
        app.sessions = {"x": {"sessionId": "x", "pid": 1, "name": "fake", "status": "idle", "_wait": 5}}
        t = app.query_one("#waiting")
        t.clear(); t.add_row("5s", "fake", "idle", "", "", key="x")
        t.focus(); await pilot.press("enter"); await pilot.pause(0.2)
        await pilot.click("#waiting", offset=(4, 2)); await pilot.pause(0.2)
        assert hits == ["x", "x"], hits
        for _ in range(len(gotclaude.ORDER)):
            await pilot.press("t")
        assert app.scheme == "phosphor"
        shown = lambda: "API " in str(app.query_one("#side").render())
        before = shown()
        await pilot.press("a"); await pilot.pause(0.2)
        assert shown() != before  # a toggles the API line
        await pilot.press("a"); await pilot.pause(0.5)
        assert shown() == before  # and toggles back, leaving the saved setting as it was
        await pilot.resize_terminal(60, 40); await pilot.pause(0.5)
        assert "% used" in str(app.query_one("#limits").render())  # narrow: stacked, no wrapping
        await pilot.resize_terminal(140, 40); await pilot.pause(0.5)
        assert "% used" not in str(app.query_one("#limits").render())
        app.save_screenshot("gotclaude.svg", path=".")
    print("gotclaude ok")


asyncio.run(main())
