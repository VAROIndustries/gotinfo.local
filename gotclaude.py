"""gotclaude — Claude plan status in the gothack terminal style.

  LIMITS     every limit the usage endpoint reports: 5h session, 1w all models, 1w Fable, and any new
             scoped limit (Duet, ...) as soon as the endpoint starts returning it
  CREDITS    usage credits spent / monthly cap
  1W SPLIT   share of the weekly window per surface (Claude Code, Chats, Cowork, ...)
  API        month-to-date API spend (Anthropic Admin API, needs ANTHROPIC_ADMIN_KEY)
  WAITING    local Claude Code sessions that are idle, i.e. waiting on your reply

Usage comes from api.anthropic.com/api/oauth/usage with Claude Code's own login
(~/.claude/.credentials.json). Claude Code refreshes that token; gotclaude only reads it.

  python gotclaude.py [--theme phosphor|amber|ice|cyberpunk|2077|mcrn|unn|belter|proto]
Keys: Enter/click a waiting session = raise its terminal (or open it on claude.ai/code if it has no local
window), w = open the selected session on claude.ai/code, t = theme, a = show/hide the API line (remembered),
r = refresh now, q = quit.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import psutil
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid
from textual.widgets import DataTable, Footer, Static

from gotinfo import load_prefs, save_prefs
from gothack import ORDER, PALETTES, make_theme

CLAUDE_DIR = Path.home() / ".claude"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
COST_URL = "https://api.anthropic.com/v1/organizations/cost_report"
USAGE_EVERY = 120  # seconds; the endpoint is rate limited per account (shared with every launch), numbers move slowly
BACKOFF_MAX = 900  # 429s come with Retry-After: 0, so back off ourselves: 2, 4, 8, then 15 min
SESSIONS_EVERY = 3
CACHE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "gotinfo.local" / "usage.json"  # survives relaunches


# ── data ─────────────────────────────────────────────────────────────────────

def _get(url: str, headers: dict) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "gotclaude", **headers})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def fetch_usage() -> dict:
    tok = json.loads((CLAUDE_DIR / ".credentials.json").read_text())["claudeAiOauth"]
    d = _get(USAGE_URL, {"Authorization": f"Bearer {tok['accessToken']}", "anthropic-beta": "oauth-2025-04-20"})
    d["_plan"] = f"{tok.get('subscriptionType', '?')} / {tok.get('rateLimitTier', '?')}"
    return d


def next_delay(backoff: float, rate_limited: bool) -> float:
    """Backoff after a usage fetch: 0 on success, else doubles from 2 min up to BACKOFF_MAX."""
    return min(max(backoff * 2, USAGE_EVERY), BACKOFF_MAX) if rate_limited else 0


def load_cache() -> tuple[dict | None, float]:
    try:
        c = json.loads(CACHE.read_text())
        return c["usage"], c["at"]
    except Exception:  # missing or corrupt cache just means fetch now
        return None, 0.0


def save_cache(usage: dict, at: float):
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps({"usage": usage, "at": at}))
    except OSError:
        pass


def key_problem(key: str) -> str | None:
    """Only Admin keys (sk-ant-admin...) can read the cost report; service and API keys get a bare 403."""
    return None if key.startswith("sk-ant-admin") else f"{key[:11]}... is not an Admin key (needs sk-ant-admin01-...)"


def admin_key() -> str | None:
    """ANTHROPIC_ADMIN_KEY from this process, else the saved user variable: Windows Terminal gives new tabs
    the environment it started with, so a variable set after that is missing from os.environ."""
    key = os.environ.get("ANTHROPIC_ADMIN_KEY")
    if key or sys.platform != "win32":
        return key
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return winreg.QueryValueEx(k, "ANTHROPIC_ADMIN_KEY")[0] or None
    except OSError:
        return None


def fetch_api_cost(key: str, now: datetime) -> float:
    """Month-to-date API spend in USD. Amounts come back as decimal strings in cents."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    total, page = 0.0, None
    while True:  # ponytail: one bucket per day, max 31 per month, so this is 1 to 2 pages
        url = f"{COST_URL}?starting_at={start}&bucket_width=1d&limit=31" + (f"&page={page}" if page else "")
        d = _get(url, {"x-api-key": key, "anthropic-version": "2023-06-01"})
        total += sum(float(r.get("amount") or 0) for b in d.get("data", []) for r in b.get("results", []))
        if not d.get("has_more"):
            return total / 100
        page = d["next_page"]


def limit_label(lim: dict) -> str:
    kind, scope = lim.get("kind", "?"), lim.get("scope") or {}
    if kind == "session":
        return "5H SESSION"
    if kind == "weekly_all":
        return "1W ALL MODELS"
    name = " ".join(filter(None, ((scope.get(k) or {}).get("display_name") for k in ("model", "surface"))))
    period = "1W" if lim.get("group") == "weekly" else lim.get("group", "").upper()
    return f"{period} {name.upper() or kind.upper()}".strip()


def limits(d: dict) -> list[tuple[str, float, str | None]]:
    """(label, percent, resets_at) for every limit, falling back to the older five_hour/seven_day keys."""
    out = [(limit_label(l), l.get("percent_precise", l.get("percent", 0)), l.get("resets_at")) for l in d.get("limits") or []]
    if not out:
        for key, label in (("five_hour", "5H SESSION"), ("seven_day", "1W ALL MODELS")):
            if d.get(key):
                out.append((label, d[key].get("utilization", 0), d[key].get("resets_at")))
    return out


def credits(d: dict) -> tuple[float, float] | None:
    """(used, cap) in dollars, or None when usage credits are off."""
    s = d.get("spend") or {}
    spent, cap = (s.get("spent") or {}).get("credits"), ((s.get("cap") or {}).get("credits"))
    if not s.get("enabled") or not spent or not cap:
        return None
    return spent["amount_minor"] / 10 ** spent["exponent"], cap["amount_minor"] / 10 ** cap["exponent"]


def waiting_sessions(now_ms: int, alive=psutil.pid_exists) -> list[dict]:
    """Live local Claude sessions that are not busy, longest wait first."""
    out = []
    for f in (CLAUDE_DIR / "sessions").glob("*.json"):
        try:
            s = json.loads(f.read_text())
        except (OSError, ValueError):
            continue  # file being rewritten by its session
        if s.get("status") != "busy" and alive(s.get("pid", -1)):
            s["_wait"] = (now_ms - s.get("statusUpdatedAt", now_ms)) / 1000
            out.append(s)
    return sorted(out, key=lambda s: -s["_wait"])


def _focus_child(pid: int) -> int:
    """Runs in a console-less helper process: attach to pid's console, raise the window that owns it.
    In Windows Terminal that is the WT window; it shows whichever tab was last active there."""
    import ctypes
    k, u = ctypes.windll.kernel32, ctypes.windll.user32
    k.GetConsoleWindow.restype = u.GetWindow.restype = ctypes.c_void_p
    if not k.AttachConsole(pid):
        return 1
    con = k.GetConsoleWindow()
    hwnd = u.GetWindow(ctypes.c_void_p(con), 4) or con  # GW_OWNER: WT window for a ConPTY, else conhost itself
    if not hwnd:
        return 1
    hwnd = ctypes.c_void_p(hwnd)
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)  # SW_RESTORE
    u.keybd_event(0x12, 0, 0, 0)  # tap Alt: lifts the foreground lock so SetForegroundWindow is honoured
    u.keybd_event(0x12, 0, 2, 0)
    return 0 if u.SetForegroundWindow(hwnd) else 1


def focus_session(s: dict) -> str:
    """Bring a session to the front: its local terminal window, else its claude.ai/code page."""
    import subprocess
    import webbrowser
    if s.get("entrypoint") == "cli" and sys.platform == "win32":
        # Separate process because attaching to another console would detach this TUI from its own.
        cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)])
        r = subprocess.run(cmd + ["--focus", str(s["pid"])], creationflags=0x08, timeout=10)  # DETACHED_PROCESS
        if r.returncode == 0:
            return "window"
    if s.get("bridgeSessionId"):
        webbrowser.open(f"https://claude.ai/code/{s['bridgeSessionId']}")
        return "web"
    return ""


def fmt_dur(sec: float) -> str:
    sec = max(0, int(sec))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m:02d}m" if h else f"{m}m {sec % 60:02d}s"


def fmt_reset(iso: str | None, now: datetime) -> str:
    if not iso:
        return ""
    return "resets in " + fmt_dur((datetime.fromisoformat(iso) - now).total_seconds())


def bar(pct: float, width: int) -> str:
    n = round(max(0.0, min(100.0, pct)) / 100 * width)
    return "█" * n + "░" * (width - n)


# ── app ──────────────────────────────────────────────────────────────────────

CSS = """
Screen { background: $background; color: $foreground; }
#status { height: 1; padding: 0 1; color: $secondary; }
Grid { grid-size: 2; grid-columns: 3fr 2fr; grid-rows: auto 1fr; height: 1fr; }
.panel { border: round $secondary; border-title-color: $foreground; padding: 0 1; height: auto; }
#waiting { column-span: 2; height: 1fr; }
DataTable { background: $background; }
.stacked Grid { grid-size: 1; grid-columns: 1fr; grid-rows: auto auto 1fr; }
.stacked #waiting { column-span: 1; overflow-x: hidden; }
"""
STACK_BELOW = 80  # ponytail: app width where 3fr/2fr starts wrapping the side panel; one column below it


class Panel(Static):
    def on_resize(self):  # the panel's own Resize carries its new size; the App's fires before layout
        self.app.render_usage()


class GotClaude(App):
    CSS = CSS
    TITLE = "gotclaude"
    BINDINGS = [Binding("t", "scheme", "Theme"), Binding("r", "refresh", "Refresh"), Binding("w", "web", "Open on web"), Binding("a", "toggle_api", "API line"), Binding("q", "quit", "Quit")]

    def __init__(self, scheme: str = "phosphor"):
        super().__init__()
        self.scheme = scheme
        self.usage: dict | None = None
        self.usage_err = ""
        self.usage_at = 0.0
        self.delay = 0.0  # current 429 backoff; 0 = none
        self.next_fetch = 0.0
        self.api: float | str | None = None
        self.settings = load_prefs("gotclaude")
        self.sessions: dict[str, dict] = {}

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Grid():
            yield Panel(id="limits", classes="panel")
            yield Panel(id="side", classes="panel")
            yield DataTable(id="waiting", classes="panel", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_resize(self, event):  # flip the class; the panels' own Resize then re-renders at the new width
        self.set_class(event.size.width < STACK_BELOW, "stacked")

    def on_mount(self):
        for name in ORDER:
            self.register_theme(make_theme(name))
        self.theme = f"gothack-{self.scheme}"
        self.query_one("#limits").border_title = "PLAN LIMITS"
        self.query_one("#side").border_title = "CREDITS / API / 1W SPLIT"
        t = self.query_one("#waiting", DataTable)
        t.border_title = "WAITING ON YOU"
        t.add_columns("WAITING", "STATUS", "SESSION", "KIND", "DIRECTORY")  # short columns first: narrow cuts the long ones
        self.usage, self.usage_at = load_cache()
        self.next_fetch = self.usage_at + USAGE_EVERY  # a fresh cache means no usage call on launch
        self.set_interval(SESSIONS_EVERY, self.tick)
        self.set_interval(15, lambda: time.time() >= self.next_fetch and self.refresh_data(True))
        self.tick()
        self.refresh_data(time.time() >= self.next_fetch)

    def action_scheme(self):
        self.scheme = ORDER[(ORDER.index(self.scheme) + 1) % len(ORDER)]
        self.theme = f"gothack-{self.scheme}"
        self.settings["scheme"] = self.scheme
        save_prefs("gotclaude", self.settings)
        self.render_usage()

    def action_toggle_api(self):
        self.settings["hide_api"] = not self.settings.get("hide_api")
        save_prefs("gotclaude", self.settings)
        self.render_usage()
        if not self.settings["hide_api"]:
            self.refresh_data(False)  # fill the line back in without spending a usage call

    def action_refresh(self):
        self.refresh_data(True)

    @work(thread=True, exclusive=True)
    def refresh_data(self, usage_too: bool):
        usage, at, err = self.usage, self.usage_at, self.usage_err
        if usage_too:
            limited = False
            try:
                usage, at, err = fetch_usage(), time.time(), ""
                save_cache(usage, at)
            except urllib.error.HTTPError as e:  # expired token, endpoint change: keep last numbers, show why
                limited = e.code == 429
                err = f"usage fetch failed: HTTP {e.code} {e.reason}"
            except Exception as e:  # offline
                err = f"usage fetch failed: {e}"
            self.delay = next_delay(self.delay, limited)
            self.next_fetch = time.time() + (self.delay or USAGE_EVERY)
            if limited:
                err = f"usage rate limited, retry in {fmt_dur(self.delay)}"
        key = None if self.settings.get("hide_api") else admin_key()  # hidden: skip the Admin API call too
        try:
            api = (key_problem(key) or fetch_api_cost(key, datetime.now(timezone.utc))) if key else None
        except urllib.error.HTTPError as e:  # the body says why (e.g. 403: key's account lacks cost permission)
            try:
                api = f"HTTP {e.code}: {json.load(e)['error']['message']}"
            except Exception:
                api = f"HTTP {e.code}"
        except Exception as e:
            api = f"failed: {e}"
        self.call_from_thread(self._set_usage, usage, at, err, api)

    def _set_usage(self, usage, at, err, api):
        self.usage, self.usage_at, self.usage_err, self.api = usage, at, err, api
        self.render_usage()

    def color(self, pct: float) -> str:
        p = PALETTES[self.scheme]
        return p["bad"] if pct >= 80 else p["warn"] if pct >= 50 else p["fg"]

    def render_usage(self):
        p, d, now = PALETTES[self.scheme], self.usage or {}, datetime.now(timezone.utc)
        cw = self.query_one("#limits").content_size.width
        narrow = cw < 48  # ponytail: below this the one-line layout wraps, so stack label / bar / detail
        rows = []
        for label, pct, reset in limits(d):
            if narrow:
                rows.append(f"[bold]{label}[/]\n[{self.color(pct)}]{bar(pct, max(10, cw))}[/]\n"
                            f"[{self.color(pct)}]{pct:.1f}% used[/]  [{p['dim']}]{fmt_reset(reset, now)}[/]")
            else:
                rows.append(f"[bold]{label:<18}[/] [{self.color(pct)}]{bar(pct, max(10, cw - 26))} {pct:5.1f}%[/]\n"
                            f"{'':<18} [{p['dim']}]{fmt_reset(reset, now)}[/]")
        self.query_one("#limits", Static).update("\n".join(rows) or "[dim]waiting for first fetch...[/]")

        sw = self.query_one("#side").content_size.width
        narrow = sw < 48
        sep = "\n" if narrow else "  "
        side = []
        c = credits(d)
        if c:
            pct = c[0] / c[1] * 100 if c[1] else 0
            side.append(f"[bold]USAGE CREDITS[/]{sep}[{self.color(pct)}]${c[0]:,.2f} / ${c[1]:,.2f}"
                        f"{sep}{bar(pct, max(10, sw) if narrow else 12)}[/]")
        else:
            side.append("[bold]USAGE CREDITS[/]  off")
        api = ("[dim]set ANTHROPIC_ADMIN_KEY[/]" if self.api is None
               else f"[{p['bad']}]{self.api}[/]" if isinstance(self.api, str) else f"${self.api:,.2f} this month")
        if not self.settings.get("hide_api"):
            side.append(f"[bold]API[/]{sep if narrow else '            '}{api}")
        rows = (d.get("seven_day_breakdown") or {}).get("rows") or []
        if rows:
            side.append("")
            for r in rows:
                if narrow:
                    side.append(f"{r['display_name']}\n{bar(r['percent'], max(10, sw))}\n"
                                f"{r['percent']}% used  [{p['dim']}]{r['percent_of_limit']}% of limit[/]")
                else:
                    side.append(f"{r['display_name']:<14} {bar(r['percent'], 12)} {r['percent']:3d}%"
                                f" [{p['dim']}]({r['percent_of_limit']}% of limit)[/]")
        self.query_one("#side", Static).update("\n".join(side))
        self.render_status()

    def render_status(self):
        p = PALETTES[self.scheme]
        plan = (self.usage or {}).get("_plan", "")
        age = f"updated {fmt_dur(time.time() - self.usage_at)} ago" if self.usage_at else "fetching..."
        err = f"  [{p['bad']}]{self.usage_err}[/]" if self.usage_err else ""
        self.query_one("#status", Static).update(f"CLAUDE STATUS  //  {plan}  //  {age}{err}")

    def selected(self) -> dict | None:
        t = self.query_one("#waiting", DataTable)
        if not t.row_count:
            return None
        return self.sessions.get(t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value)

    def on_data_table_row_selected(self, event):  # Enter or click
        s = self.sessions.get(event.row_key.value)
        if s:
            self.notify(f"{s.get('name')}: " + {"window": "terminal raised", "web": "opened in browser"}.get(focus_session(s), "no window or web link"))

    def action_web(self):
        s = self.selected()
        if s and s.get("bridgeSessionId"):
            import webbrowser
            webbrowser.open(f"https://claude.ai/code/{s['bridgeSessionId']}")

    def tick(self):
        t = self.query_one("#waiting", DataTable)
        rows = waiting_sessions(int(time.time() * 1000))
        keep = (self.selected() or {}).get("sessionId")  # rebuild every tick, but keep the cursor on the same session
        self.sessions = {s.get("sessionId", str(s["pid"])): s for s in rows}
        t.clear()
        for key, s in self.sessions.items():
            t.add_row(fmt_dur(s["_wait"]), s.get("status", "?"), s.get("name", "?"), s.get("kind", ""), s.get("cwd", ""), key=key)
        if keep in self.sessions:
            t.move_cursor(row=t.get_row_index(keep))
        t.border_title = f"WAITING ON YOU ({len(rows)})"
        self.render_status()


def _selftest():
    sample = {
        "limits": [
            {"kind": "session", "group": "session", "percent_precise": 53.4, "resets_at": "2026-12-10T21:40:00+00:00"},
            {"kind": "weekly_all", "group": "weekly", "percent": 17},
            {"kind": "weekly_scoped", "group": "weekly", "percent": 3, "scope": {"model": {"display_name": "Fable"}}},
            {"kind": "weekly_scoped", "group": "weekly", "percent": 9, "scope": {"surface": {"display_name": "Duet"}}},
        ],
        "spend": {"enabled": True, "spent": {"credits": {"amount_minor": 593, "exponent": 2}},
                  "cap": {"credits": {"amount_minor": 1000, "exponent": 2}}},
    }
    assert [l[0] for l in limits(sample)] == ["5H SESSION", "1W ALL MODELS", "1W FABLE", "1W DUET"]
    assert limits(sample)[0][1] == 53.4
    assert limits({"five_hour": {"utilization": 5}})[0] == ("5H SESSION", 5, None)
    assert credits(sample) == (5.93, 10.0)
    assert credits({"spend": {"enabled": False}}) is None
    assert bar(50, 10) == "█████░░░░░" and bar(150, 4) == "████"
    assert fmt_dur(3725) == "1h 02m" and fmt_dur(65) == "1m 05s" and fmt_dur(90000) == "1d 1h"
    now = datetime(2026, 12, 10, 20, 40, tzinfo=timezone.utc)
    assert fmt_reset("2026-12-10T21:40:00+00:00", now) == "resets in 1h 00m"
    assert next_delay(0, True) == 120 and next_delay(120, True) == 240 and next_delay(800, True) == 900
    assert next_delay(480, False) == 0
    assert key_problem("sk-ant-svc-xyz") and key_problem("sk-ant-api03-xyz") and not key_problem("sk-ant-admin01-xyz")
    print("gotclaude selftest ok")


def main():
    if "--focus" in sys.argv:
        sys.exit(_focus_child(int(sys.argv[sys.argv.index("--focus") + 1])))
    if "--selftest" in sys.argv:
        return _selftest()
    scheme = sys.argv[sys.argv.index("--theme") + 1] if "--theme" in sys.argv else load_prefs("gotclaude").get("scheme", "phosphor")
    GotClaude(scheme if scheme in PALETTES else "phosphor").run()


if __name__ == "__main__":
    main()
