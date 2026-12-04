"""Headless smoke test for gothack: boot screen, vitals (real GPU readers), tables, dossier, schemes. Run: python test_gothack.py"""
import asyncio
import gothack


async def main():
    gothack._selftest()
    app = gothack.GotHack(boot=True)
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause(0.5)
        assert isinstance(app.screen, gothack.BootScreen), "boot screen not shown"
        await pilot.press("space")  # any key skips
        await pilot.pause(3.0)
        assert not isinstance(app.screen, gothack.BootScreen)
        assert app.query_one("#tports").row_count > 0, "no open ports listed"
        for k in app.vitals:
            assert len(app.vhist[k]) == gothack.gotinfo.HISTORY, k
        gpu = {k: app.vhist[k][-1] for k in app.vitals if k[0] == "g"}
        depth = len(app.screen_stack)
        for key in ("1", "2"):
            await pilot.press(key)
            await pilot.press("enter")
            await pilot.pause(1.3)
            assert isinstance(app.screen, gothack.HackDetail), key
            await pilot.press("enter")
            await pilot.pause(0.3)
            assert len(app.screen_stack) == depth, key
        for _ in range(3):
            await pilot.press("t")
        assert app.scheme == "phosphor"
        await pilot.press("v")
        assert not app.query_one("#vitals").display
        await pilot.press("v")
        print(f"gothack smoke ok: vitals={app.vitals} gpu={gpu} traced={app.traced}")

asyncio.run(main())
