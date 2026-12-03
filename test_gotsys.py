"""Headless smoke test for gotsys: boots, graphs move, table fills, keys work. Run: python test_gotsys.py"""
import asyncio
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
        if len(sys.argv) > 1:
            app.save_screenshot(filename=sys.argv[1])
        print(f"smoke ok: {t.row_count} procs, tick {ms:.0f} ms, gpu={app.gpu.latest or app.gpu.error}")

asyncio.run(main())
