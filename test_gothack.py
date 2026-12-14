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
            await pilot.pause(0.1)
            ship = "ship" in gothack.PALETTES[app.scheme]  # Expanse skins re-chrome the console; the rest must not
            vitals = app.query_one("#vitals")
            assert app.has_class("ship") == ship, app.scheme
            assert (vitals.border_title == "SHIP STATUS") == ship, (app.scheme, vitals.border_title)
            assert vitals.styles.border_top[0] == ("round" if ship else "heavy"), (app.scheme, vitals.styles.border_top)
        assert app.scheme == "phosphor"
        assert {"mcrn", "unn", "belter", "proto"} <= set(gothack.ORDER)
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

    # An Expanse skin boots as a ship console, and its chrome reaches the modal detail screen too.
    app = gothack.GotHack(boot=True, scheme="mcrn")
    async with app.run_test(size=(160, 45)) as pilot:
        await pilot.pause(0.5)
        boot = "\n".join(app.boot_lines())
        assert "REACTOR START-UP" in boot and "MCRN" in boot and "DECRYPTING" not in boot, boot
        await pilot.press("space")
        await pilot.pause(1.0)
        await pilot.press("2")
        await pilot.press("enter")
        await pilot.pause(1.0)
        box = app.screen.query_one("#detail")
        assert box.border_title.startswith("CONTACT PROFILE"), box.border_title
        assert box.styles.border_top[0] == "round", box.styles.border_top
        await pilot.press("escape")
        await pilot.pause(1.2)
        assert "MCRN // TACTICAL OPS" in str(app.query_one("#topbar").render())
    print("gothack ship skin ok")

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
