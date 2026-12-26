"""Headless smoke test for gotagents: multi-provider rendering, responsive grid, sessions, toggles & themes.
Run: python test_gotagents.py
"""
import asyncio
import tempfile
import time
from pathlib import Path

import gotinfo

tmp = Path(tempfile.mkdtemp())
gotinfo.PREFS_DIR = tmp  # never touch real saved prefs

import gotclaude
import gotagents

gotclaude.CACHE = tmp / "usage.json"
gotagents.CACHE = tmp / "agents_cache.json"


SAMPLE_CLAUDE = {
    "_plan": "max / default_claude_max_20x",
    "limits": [
        {"kind": "session", "group": "session", "percent_precise": 38.4, "resets_at": "2026-12-26T18:30:00+00:00"},
        {"kind": "weekly_all", "group": "weekly", "percent": 17, "resets_at": "2026-12-30T00:00:00+00:00"},
        {"kind": "weekly_scoped", "group": "weekly", "percent": 4, "scope": {"model": {"display_name": "Fable"}}},
    ],
    "spend": {
        "enabled": True,
        "spent": {"credits": {"amount_minor": 593, "exponent": 2}},
        "cap": {"credits": {"amount_minor": 1000, "exponent": 2}},
    },
    "seven_day_breakdown": {
        "rows": [{"display_name": "Claude Code", "percent": 72, "percent_of_limit": 12}]
    },
}

SAMPLE_AGY = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.91, "reset_time": "2026-12-26T20:41:31Z"},
                        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.84, "reset_time": "2026-12-29T18:44:41Z"},
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0},
                        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.95},
                    ],
                },
            ],
        },
    },
}

SAMPLE_OPENAI = {
    "plan_type": "plus",
    "rate_limit": {
        "primary_window": {"used_percent": 22, "limit_window_seconds": 18000, "reset_after_seconds": 7200},
        "secondary_window": {"used_percent": 48, "limit_window_seconds": 604800, "reset_after_seconds": 259200},
    },
    "credits": {"has_credits": True, "unlimited": False, "balance": 12.50},
}


async def main():
    gotagents._selftest()

    # Stub detection, fetches, and sessions so the smoke test is deterministic and offline-safe.
    gotagents.detect_providers = lambda: ["claude", "agy"]
    gotclaude.fetch_usage = lambda: dict(SAMPLE_CLAUDE)
    gotclaude.admin_key = lambda: None
    gotclaude.waiting_sessions = lambda now_ms, alive=None: [
        {"sessionId": "c1", "pid": 1, "name": "fix-auth", "status": "idle", "kind": "cli", "cwd": r"C:\Projects\api", "_wait": 420}
    ]
    gotagents.fetch_agy_usage = lambda exe=None: dict(SAMPLE_AGY)
    gotagents.fetch_agy_sessions = lambda exe=None: [
        {"provider": "agy", "id": "a1", "name": "Build Got Agents", "status": "active", "kind": "agy", "detail": "3.3 MB", "_wait": 65}
    ]
    gotagents.fetch_codex_usage = lambda base=None: dict(SAMPLE_OPENAI)
    gotagents.openai_admin_key = lambda: None
    gotagents.codex_sessions = lambda now_ts=None: []

    # Pretend ~/.claude/.credentials.json exists for the stubbed fetch path.
    fake_claude = tmp / ".claude"
    fake_claude.mkdir(exist_ok=True)
    (fake_claude / ".credentials.json").write_text("{}")
    gotclaude.CLAUDE_DIR = fake_claude

    app = gotagents.GotAgents()
    async with app.run_test(size=(140, 40)) as pilot:
        for _ in range(20):
            await pilot.pause(0.15)
            if app.state["claude"]["usage"] and app.state["agy"]["usage"]:
                break

        # 1. Both detected providers render side-by-side; OpenAI is hidden until `p` is pressed.
        assert "5H SESSION" in str(app.query_one("#prov-claude").render())
        assert "GEMINI 5H" in str(app.query_one("#prov-agy").render())
        assert app.query_one("#prov-openai").has_class("hidden")
        assert app.query_one("#providers").has_class("cols-2")

        # 2. Unified sessions table has both claude and agy rows, click/Enter triggers focus_agent_session.
        t = app.query_one("#waiting")
        assert t.row_count == 2, t.row_count
        hits = []
        gotagents.focus_agent_session = lambda s: hits.append((s["provider"], s["id"])) or "window"
        t.focus()
        await pilot.press("enter")
        await pilot.pause(0.15)
        await pilot.click("#waiting", offset=(4, 2))
        await pilot.pause(0.15)
        assert hits == [("claude", "c1"), ("claude", "c1")], hits

        # 3. `p` toggles showing unconfigured providers (3 columns at width 140).
        await pilot.press("p")
        await pilot.pause(0.2)
        assert not app.query_one("#prov-openai").has_class("hidden")
        assert "not detected" in str(app.query_one("#prov-openai").render())
        assert app.query_one("#providers").has_class("cols-3")

        # 4. Responsive breakpoints: medium -> 2 cols, narrow -> 1 col + stacked narrow bars.
        await pilot.resize_terminal(110, 40)
        await pilot.pause(0.2)
        assert app.query_one("#providers").has_class("cols-2")
        await pilot.resize_terminal(60, 40)
        await pilot.pause(0.2)
        assert app.query_one("#providers").has_class("cols-1")
        await pilot.resize_terminal(42, 40)
        await pilot.pause(0.2)
        assert "% used" in str(app.query_one("#prov-agy").render())

        # Back to wide + detected mode (2 providers) for screenshot & remaining checks.
        await pilot.press("p")
        await pilot.resize_terminal(140, 40)
        await pilot.pause(0.2)
        assert app.query_one("#providers").has_class("cols-2")

        # 5. `a` toggles API line on/off.
        has_api = lambda: "ANTHROPIC_ADMIN_KEY" in str(app.query_one("#prov-claude").render())
        assert has_api()
        await pilot.press("a")
        await pilot.pause(0.15)
        assert not has_api()
        await pilot.press("a")
        await pilot.pause(0.2)
        assert has_api()

        # 6. `t` cycles through every theme back to phosphor.
        for _ in range(len(gotagents.ORDER)):
            await pilot.press("t")
        assert app.scheme == "phosphor"

        # 7. Simulate all 3 providers configured & loaded (including OpenAI) and verify rendering.
        app.detected = ["claude", "agy", "openai"]
        app.state["openai"]["usage"] = dict(SAMPLE_OPENAI)
        app.state["openai"]["at"] = time.time()
        app._update_layout()
        app.render_all()
        await pilot.pause(0.2)
        assert app.query_one("#providers").has_class("cols-3")
        assert "5H SESSION" in str(app.query_one("#prov-openai").render())
        assert "$12.50 remaining" in str(app.query_one("#prov-openai").render())
        app.save_screenshot("gotagents.svg", path=".")

    print("gotagents ok")


asyncio.run(main())
