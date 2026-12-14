"""Headless smoke test for gotsys: boots, graphs move, table fills, keys work. Run: python test_gotsys.py"""
import asyncio
import tempfile
from pathlib import Path

import gotinfo

gotinfo.PREFS_DIR = Path(tempfile.mkdtemp())  # never touch the real saved prefs
import sys
import time

import gotsys

SIZE = tuple(map(int, sys.argv[2].split("x"))) if len(sys.argv) > 2 else (140, 40)


async def main():
    gotsys._selftest()
    app = gotsys.GotSys()
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause(3.5)
        assert any(app.hist["cpu"]) and any(app.hist["ram"]), "cpu/ram history never moved"
        t = app.query_one("#tprocs")
        assert t.row_count > 10, t.row_count
        t0 = time.perf_counter()
        app.tick()
        ms = (time.perf_counter() - t0) * 1000
        for k in ("s", "s", "k"):
            await pilot.press(k)
        await pilot.pause(1.2)
        assert app.query_one("#cores").display
        h0 = app.query_one("#sp-cpu").size.height
        await pilot.press("v")  # -> Network
        await pilot.pause(1.2)
        assert app.query_one("#tnet").display and not app.query_one("#tprocs").display
        assert app.query_one("#tnet").row_count > 0, "network view empty"
        await pilot.press("v")  # -> graphs only
        await pilot.pause(0.5)
        assert not app.query_one("#tnet").display and not app.query_one("#tprocs").display
        h1 = app.query_one("#sp-cpu").size.height
        assert h1 > h0 * 2, (h0, h1)
        await pilot.press("v")  # -> back to processes
        await pilot.pause(0.5)
        assert app.query_one("#tprocs").display and app.query_one("#sp-cpu").size.height == h0
        # t: stock look -> every palette -> back to stock; the pick is saved
        assert (app.scheme, app.theme) == ("default", "textual-dark")
        await pilot.press("t")
        assert (app.scheme, app.theme) == ("phosphor", "gothack-phosphor")
        assert gotinfo.load_prefs("gotsys")["scheme"] == "phosphor"
        for _ in range(len(gotinfo.SCHEMES) - 1):
            await pilot.press("t")
        assert (app.scheme, app.theme) == ("default", "textual-dark")
        if len(sys.argv) > 1:
            app.save_screenshot(filename=sys.argv[1])
        print(f"smoke ok: {t.row_count} procs, tick {ms:.0f} ms, gpu={app.gpu.latest or app.gpu.error}")

asyncio.run(main())
