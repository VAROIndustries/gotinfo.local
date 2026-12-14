"""Headless smoke test for gothack: boot screen, vitals (real GPU readers), tables, dossier, schemes. Run: python test_gothack.py"""
import asyncio
import tempfile
from pathlib import Path

import gotinfo

gotinfo.PREFS_DIR = Path(tempfile.mkdtemp())  # never touch the real saved prefs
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
        for _ in range(len(gothack.ORDER)):
            await pilot.press("t")
        assert app.scheme == "phosphor"
        await pilot.press("v")
        assert not app.query_one("#vitals").display
        await pilot.press("v")
        print(f"gothack smoke ok: vitals={app.vitals} gpu={gpu} traced={app.traced}")

    # Restart carries preferences into the next app.
    app = gothack.GotHack(boot=False)
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause(0.5)
        for key in ("t", "s", "c", "v", "2"):
            await pilot.press(key)
        app.restart()
    prefs = app.return_value
    assert prefs == {"scheme": "amber", "sort": 1, "hide_closed": True, "vitals": False, "tab": "ports"}, prefs
    app = gothack.GotHack(boot=False, scheme=prefs["scheme"], prefs=prefs)
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause(0.5)
        assert (app.scheme, app.sort, app.hide_closed) == ("amber", 1, True)
        assert not app.query_one("#vitals").display
        assert app.query_one(gothack.TabbedContent).active == "ports"
    print("gothack restart ok")

asyncio.run(main())


async def persisted():
    """Theme/sort/vitals/always-admin survive a fresh launch via the prefs file."""
    gotinfo.PREFS_DIR = Path(tempfile.mkdtemp())
    app = gothack.GotHack(boot=False)
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause(0.3)
        for key in ("t", "s", "v", "A"):
            await pilot.press(key)
    saved = gotinfo.load_prefs("gothack")
    assert saved == {"scheme": "amber", "sort": 1, "vitals": False, "always_admin": True}, saved
    app = gothack.GotHack(boot=False)
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause(0.3)
        assert app.sort == 1 and not app.query_one("#vitals").display
    print("gothack prefs ok")

asyncio.run(persisted())
