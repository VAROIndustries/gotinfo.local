"""gotagents — unified multi-agent / LLM status dashboard in the gothack terminal style.

Auto-detects installed/configured AI coding agents on this machine and shows them all on one screen:
  CLAUDE          plan limits, usage credits, 1w surface split, Anthropic Admin API spend, waiting sessions
  GOOGLE // AGY   Antigravity quotas via `agy usage --json` (Gemini + 3P model pools) & active conversations
  OPENAI // CODEX ChatGPT/Codex plan windows (`~/.codex/auth.json`), OpenAI Admin API spend & live sessions

  python gotagents.py [--theme phosphor|amber|ice|cyberpunk|2077|mcrn|unn|belter|proto]
Keys: Enter/click a session = raise its terminal (or open/resume it), w = open selected session on web,
t = theme, a = show/hide API spend lines, p = show all vs detected providers, r = refresh now, q = quit.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import psutil
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid
from textual.widgets import DataTable, Footer, Static

import gotclaude
from gotinfo import ORDER, PALETTES, load_prefs, make_theme, save_prefs

USAGE_EVERY = 120       # seconds between remote usage polls per provider
SESSIONS_EVERY = 3      # seconds between local session refreshes
AGY_SESSIONS_EVERY = 12 # `agy conversations list` spawns a subprocess, so poll a bit slower
CACHE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "gotinfo.local" / "agents_cache.json"
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
OPENAI_COST_URL = "https://api.openai.com/v1/organization/costs"

PROVIDERS = ("claude", "agy", "openai")
PROVIDER_TITLES = {"claude": "CLAUDE", "agy": "GOOGLE // AGY", "openai": "OPENAI // CODEX"}
PROVIDER_HINTS = {
    "claude": "sign in with Claude Code (~/.claude) or set ANTHROPIC_ADMIN_KEY",
    "agy": "install Google Antigravity CLI (`agy login`)",
    "openai": "sign in with Codex CLI (`codex login`) or set OPENAI_ADMIN_KEY",
}


# ── helpers ──────────────────────────────────────────────────────────────────

def _env_var(name: str) -> str | None:
    """Read an env var from this process, falling back to HKCU\\Environment on Windows."""
    val = os.environ.get(name)
    if val or sys.platform != "win32":
        return val
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return winreg.QueryValueEx(k, name)[0] or None
    except OSError:
        return None


def _get_json(url: str, headers: dict, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "gotagents", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def load_agent_cache() -> dict[str, tuple[dict, float]]:
    out: dict[str, tuple[dict, float]] = {}
    try:
        raw = json.loads(CACHE.read_text())
        for pid, entry in raw.items():
            if isinstance(entry, dict) and "usage" in entry and "at" in entry:
                out[pid] = (entry["usage"], float(entry["at"]))
    except Exception:
        pass
    # Share Claude's cache with gotclaude so switching between apps doesn't burn rate-limit calls.
    c_usage, c_at = gotclaude.load_cache()
    if c_usage and c_at > out.get("claude", (None, 0.0))[1]:
        out["claude"] = (c_usage, c_at)
    return out


def save_agent_cache(provider: str, usage: dict, at: float):
    if provider == "claude":
        gotclaude.save_cache(usage, at)
    try:
        raw = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    except Exception:
        raw = {}
    raw[provider] = {"usage": usage, "at": at}
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(raw))
    except OSError:
        pass


# ── provider detection ───────────────────────────────────────────────────────

def codex_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))


def agy_exe() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    if sys.platform == "win32":
        cand = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local")) / "agy/bin/agy.exe"
        if cand.exists():
            return str(cand)
    return None


def detect_providers() -> list[str]:
    found = []
    if (gotclaude.CLAUDE_DIR / ".credentials.json").exists() or gotclaude.admin_key() or (gotclaude.CLAUDE_DIR / "sessions").exists():
        found.append("claude")
    if agy_exe() or (Path.home() / ".gemini/antigravity-cli").exists():
        found.append("agy")
    cdir = codex_dir()
    if (cdir / "auth.json").exists() or _env_var("OPENAI_ADMIN_KEY") or (cdir / "sessions").exists():
        found.append("openai")
    return found


# ── Google Antigravity (agy) backend ─────────────────────────────────────────

def _agy_group_short(name: str) -> str:
    low = name.lower()
    if "gemini" in low:
        return "GEMINI"
    if "claude" in low and "gpt" in low:
        return "CLAUDE/GPT"
    if "third" in low or "3p" in low or "partner" in low:
        return "3P MODELS"
    return re.sub(r"\s+models?\b", "", name, flags=re.I).strip().upper()[:12] or "QUOTA"


def _agy_window_short(win: str, name: str = "") -> str:
    low = (win or name).lower()
    if "5h" in low or "five" in low or "session" in low:
        return "5H"
    if "week" in low or "7d" in low or "1w" in low:
        return "1W"
    if "day" in low or "24h" in low or "1d" in low:
        return "1D"
    return (win or "?").upper()[:6]


def fetch_agy_usage(exe: str | None = None) -> dict:
    exe = exe or agy_exe()
    if not exe:
        raise FileNotFoundError("agy CLI not found on PATH")
    r = subprocess.run([exe, "usage", "--json"], capture_output=True, text=True, timeout=25, creationflags=NO_WINDOW)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or f"exit {r.returncode}").strip().splitlines()[-1]
        raise RuntimeError(msg)
    # agy may emit warnings before the JSON object; extract the last JSON line/payload cleanly.
    text = r.stdout.strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("unexpected output from `agy usage --json`")
    return json.loads(text[start:])


def agy_limits(d: dict) -> list[tuple[str, float, str | None]]:
    """Parse `agy usage --json` -> [(label, used_pct, reset_iso), ...] with 5H before 1W per group."""
    data = (d.get("command") or {}).get("data") or d.get("data") or {}
    out: list[tuple[str, float, str | None]] = []
    win_rank = {"5H": 0, "1D": 1, "1W": 2}
    for g in data.get("groups") or []:
        gname = _agy_group_short(g.get("name", ""))
        buckets = []
        for b in g.get("buckets") or []:
            w = _agy_window_short(b.get("window", ""), b.get("name", ""))
            rem = b.get("remaining_fraction")
            if rem is None:
                rem = 1.0 - float(b.get("used_fraction", 0.0))
            used_pct = max(0.0, min(100.0, (1.0 - float(rem)) * 100.0))
            buckets.append((win_rank.get(w, 9), f"{gname} {w}", used_pct, b.get("reset_time") or b.get("resets_at")))
        buckets.sort(key=lambda x: x[0])
        out.extend((lbl, pct, rst) for _, lbl, pct, rst in buckets)
    return out


def agy_credits(d: dict) -> str | None:
    """Optional AI credits / PAYG summary if `agy usage --json` reports it."""
    data = (d.get("command") or {}).get("data") or d.get("data") or {}
    c = data.get("credits") or data.get("ai_credits")
    if isinstance(c, dict):
        rem, total = c.get("remaining"), c.get("total") or c.get("limit")
        if rem is not None and total:
            return f"{rem:,.0f} / {total:,.0f} remaining"
        if rem is not None:
            return f"{rem:,.0f} remaining"
    return None


def agy_plan(d: dict) -> str:
    data = (d.get("command") or {}).get("data") or d.get("data") or {}
    plan = data.get("plan") or data.get("tier") or data.get("plan_name")
    if plan:
        return str(plan)
    groups = data.get("groups") or []
    return f"{len(groups)} quota pools" if groups else ""


_AGY_CONV_RE = re.compile(
    r"^(?P<id>[0-9a-f-]{8,})\s+(?P<size>\S+\s+\S+)\s+(?P<mod>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(?P<rest>.+)$"
)
_AGY_STATUSES = {"active", "idle", "waiting", "running", "paused", "stopped", "error", "done"}


def parse_agy_conversations(text: str, now_ts: float | None = None) -> list[dict]:
    """Parse stdout of `agy conversations list --sort age` into session dicts."""
    now_ts = time.time() if now_ts is None else now_ts
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        m = _AGY_CONV_RE.match(line)
        if not m:
            continue
        rest = m.group("rest").strip()
        parts = rest.split(None, 1)
        if parts and parts[0].lower() in _AGY_STATUSES:
            status = parts[0].lower()
            title = parts[1].strip() if len(parts) > 1 else m.group("id")[:8]
        else:
            status, title = "saved", rest
        try:
            mod_ts = datetime.strptime(m.group("mod"), "%Y-%m-%d %H:%M").timestamp()
        except ValueError:
            mod_ts = now_ts
        wait = max(0.0, now_ts - mod_ts)
        # Keep live statuses (active/idle/waiting/paused) or anything modified in the last 24h.
        if status in ("active", "idle", "waiting", "paused", "running") or wait <= 86400:
            out.append({
                "provider": "agy",
                "id": m.group("id"),
                "name": title,
                "status": status,
                "kind": "agy",
                "detail": m.group("size"),
                "_wait": wait,
            })
    return out


def fetch_agy_sessions(exe: str | None = None) -> list[dict]:
    exe = exe or agy_exe()
    if not exe:
        return []
    try:
        r = subprocess.run([exe, "conversations", "list", "--limit", "20", "--sort", "age"],
                           capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW)
        if r.returncode != 0:
            return []
        return parse_agy_conversations(r.stdout)
    except Exception:
        return []


# ── OpenAI / Codex backend ───────────────────────────────────────────────────

def openai_admin_key() -> str | None:
    return _env_var("OPENAI_ADMIN_KEY")


def openai_key_problem(key: str) -> str | None:
    return None if key.startswith("sk-admin-") else f"{key[:11]}... is not an Admin key (needs sk-admin-...)"


def fetch_openai_api_cost(key: str, now: datetime) -> float:
    """Month-to-date OpenAI organization spend in USD."""
    start = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    total, page = 0.0, None
    while True:
        url = f"{OPENAI_COST_URL}?start_time={start}&bucket_width=1d&limit=31" + (f"&page={page}" if page else "")
        d = _get_json(url, {"Authorization": f"Bearer {key}"})
        for bucket in d.get("data") or []:
            for res in bucket.get("results") or []:
                amt = res.get("amount") or {}
                total += float(amt.get("value") or 0.0)
        if not d.get("has_more") or not d.get("next_page"):
            return total
        page = d["next_page"]


def load_codex_auth(base: Path | None = None) -> tuple[str | None, str | None]:
    """Read (access_token, account_id) from `~/.codex/auth.json`."""
    p = (base or codex_dir()) / "auth.json"
    if not p.exists():
        return None, None
    raw = json.loads(p.read_text())
    toks = raw.get("tokens") if isinstance(raw.get("tokens"), dict) else raw
    token = toks.get("access_token") or raw.get("access_token")
    acct = toks.get("account_id") or raw.get("account_id")
    return token, acct


def fetch_codex_usage(base: Path | None = None) -> dict:
    token, acct = load_codex_auth(base)
    if not token:
        raise FileNotFoundError("no OAuth token in ~/.codex/auth.json")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if acct:
        headers["ChatGPT-Account-Id"] = str(acct)
    return _get_json(CODEX_USAGE_URL, headers)


def _window_tag(seconds: float | None, fallback: str) -> str:
    if not seconds:
        return fallback
    h = round(seconds / 3600)
    if h >= 168:
        return f"{h // 168}W"
    if h >= 24 and h % 24 == 0:
        return f"{h // 24}D"
    return f"{h}H" if h else fallback


def _window_reset_iso(w: dict, now_ts: float | None = None) -> str | None:
    if w.get("reset_at"):
        try:
            return datetime.fromtimestamp(float(w["reset_at"]), tz=timezone.utc).isoformat()
        except (TypeError, ValueError):
            if isinstance(w["reset_at"], str):
                return w["reset_at"]
    if w.get("reset_after_seconds") is not None:
        base = time.time() if now_ts is None else now_ts
        return datetime.fromtimestamp(base + float(w["reset_after_seconds"]), tz=timezone.utc).isoformat()
    return None


def codex_limits(d: dict, now_ts: float | None = None) -> list[tuple[str, float, str | None]]:
    """Parse `chatgpt.com/backend-api/wham/usage` -> [(label, used_pct, reset_iso), ...]."""
    out: list[tuple[str, float, str | None]] = []
    rl = d.get("rate_limit") or {}
    for key, fallback, suffix in (("primary_window", "5H", "SESSION"), ("secondary_window", "1W", "ALL MODELS")):
        w = rl.get(key)
        if isinstance(w, dict) and w.get("used_percent") is not None:
            tag = _window_tag(w.get("limit_window_seconds"), fallback)
            out.append((f"{tag} {suffix}", float(w["used_percent"]), _window_reset_iso(w, now_ts)))
    for extra in d.get("additional_rate_limits") or []:
        title = (extra.get("title") or extra.get("id") or "EXTRA").upper()
        for key, fallback in (("primary_window", "5H"), ("secondary_window", "1W")):
            w = extra.get(key)
            if isinstance(w, dict) and w.get("used_percent") is not None:
                tag = _window_tag(w.get("limit_window_seconds"), fallback)
                lbl = title if tag in title else f"{tag} {title}"
                out.append((lbl[:18], float(w["used_percent"]), _window_reset_iso(w, now_ts)))
    cr = (d.get("code_review_rate_limit") or {}).get("primary_window")
    if isinstance(cr, dict) and cr.get("used_percent") is not None:
        out.append(("CODE REVIEW", float(cr["used_percent"]), _window_reset_iso(cr, now_ts)))
    return out


def codex_credits(d: dict) -> str | None:
    c = d.get("credits")
    if not isinstance(c, dict):
        return None
    if c.get("unlimited"):
        return "unlimited"
    if c.get("has_credits") and c.get("balance") is not None:
        try:
            return f"${float(c['balance']):,.2f} remaining"
        except (TypeError, ValueError):
            return str(c["balance"])
    return "off" if c.get("has_credits") is False else None


def codex_sessions(now_ts: float | None = None) -> list[dict]:
    """Detect live local Codex CLI processes (best-effort)."""
    now_ts = time.time() if now_ts is None else now_ts
    out = []
    for proc in psutil.process_iter(["pid", "name", "cmdline", "create_time", "cwd"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in ("codex", "codex.exe"):
                continue
            cwd = proc.info.get("cwd") or ""
            ct = proc.info.get("create_time") or now_ts
            out.append({
                "provider": "openai",
                "id": f"codex-{proc.info['pid']}",
                "pid": proc.info["pid"],
                "name": Path(cwd).name if cwd else f"codex #{proc.info['pid']}",
                "status": "running",
                "kind": "codex",
                "detail": cwd,
                "_wait": max(0.0, now_ts - ct),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


# ── session focusing ─────────────────────────────────────────────────────────

def _focus_pid(pid: int) -> bool:
    if sys.platform != "win32":
        return False
    cmd = [sys.executable] + ([] if getattr(sys, "frozen", False) else [os.path.abspath(__file__)])
    r = subprocess.run(cmd + ["--focus", str(pid)], creationflags=0x08, timeout=10)
    return r.returncode == 0


def _find_agy_pid() -> int | None:
    """Find an interactive `agy.exe` CLI process (not `--server`, `usage`, or `conversations`)."""
    skip = {"server", "usage", "conversations", "acp", "update", "help"}
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if (proc.info.get("name") or "").lower() not in ("agy", "agy.exe"):
                continue
            args = [a.lower() for a in (proc.info.get("cmdline") or [])[1:]]
            if any(a in skip for a in args):
                continue
            return proc.info["pid"]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return None


def focus_agent_session(s: dict) -> str:
    prov = s.get("provider")
    if prov == "claude":
        return gotclaude.focus_session(s.get("_raw") or s)
    if prov == "openai" and s.get("pid"):
        return "window" if _focus_pid(s["pid"]) else ""
    if prov == "agy":
        if s.get("status") in ("active", "running"):
            pid = _find_agy_pid()
            if pid and _focus_pid(pid):
                return "window"
        exe = agy_exe()
        if exe and s.get("id"):
            wt = shutil.which("wt")
            if wt:
                subprocess.Popen([wt, "new-tab", exe, "-r", s["id"]], creationflags=NO_WINDOW)
            else:
                subprocess.Popen([exe, "-r", s["id"]], creationflags=0x10 if sys.platform == "win32" else 0)
            return "resumed"
    return ""


# ── unified rendering helpers ────────────────────────────────────────────────

def _fmt_reset(iso: str | None, now: datetime) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return "resets in " + gotclaude.fmt_dur((dt - now).total_seconds())
    except ValueError:
        return ""


def render_limits_block(items: list[tuple[str, float, str | None]], cw: int, color_fn, dim: str, now: datetime) -> list[str]:
    narrow = cw < 46
    rows = []
    for label, pct, reset in items:
        rst = _fmt_reset(reset, now) if reset else ("100% remaining" if pct <= 0.05 else "")
        if narrow:
            rows.append(
                f"[bold]{label}[/]\n[{color_fn(pct)}]{gotclaude.bar(pct, max(10, cw))}[/]\n"
                f"[{color_fn(pct)}]{pct:.1f}% used[/]  [{dim}]{rst}[/]"
            )
        else:
            bw = max(10, cw - 26)
            rows.append(f"[bold]{label:<18}[/] [{color_fn(pct)}]{gotclaude.bar(pct, bw)} {pct:5.1f}%[/]")
            if rst:
                rows.append(f"{'':<18} [{dim}]{rst}[/]")
    return rows


# ── app ──────────────────────────────────────────────────────────────────────

CSS = """
Screen { background: $background; color: $foreground; }
#status { height: 1; padding: 0 1; color: $secondary; }
#providers { grid-size: 2; grid-columns: 1fr 1fr; grid-rows: auto; height: auto; max-height: 68%; overflow-y: auto; }
#providers.cols-1 { grid-size: 1; grid-columns: 1fr; }
#providers.cols-2 { grid-size: 2; grid-columns: 1fr 1fr; }
#providers.cols-3 { grid-size: 3; grid-columns: 1fr 1fr 1fr; }
.panel { border: round $secondary; border-title-color: $foreground; padding: 0 1; height: auto; }
.hidden { display: none; }
#waiting { height: 1fr; }
DataTable { background: $background; }
"""


class ProviderPanel(Static):
    def on_resize(self):
        self.app.render_all()


class GotAgents(App):
    CSS = CSS
    TITLE = "gotagents"
    BINDINGS = [
        Binding("t", "scheme", "Theme"),
        Binding("r", "refresh", "Refresh"),
        Binding("w", "web", "Open on web"),
        Binding("a", "toggle_api", "API lines"),
        Binding("p", "toggle_all", "All/Detected"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, scheme: str = "phosphor"):
        super().__init__()
        self.scheme = scheme
        self.settings = load_prefs("gotagents")
        self.detected: list[str] = detect_providers()
        self.state: dict[str, dict] = {
            pid: {"usage": None, "at": 0.0, "err": "", "delay": 0.0, "next_fetch": 0.0, "api": None}
            for pid in PROVIDERS
        }
        self.agy_sessions_cache: list[dict] = []
        self._last_agy_sess = 0.0
        self.sessions: dict[str, dict] = {}

    def active_providers(self) -> list[str]:
        if self.settings.get("show_all") or not self.detected:
            return list(PROVIDERS)
        return list(self.detected)

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Grid(id="providers"):
            for pid in PROVIDERS:
                yield ProviderPanel(id=f"prov-{pid}", classes="panel")
        yield DataTable(id="waiting", classes="panel", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def _update_layout(self, width: int | None = None):
        w = self.size.width if width is None else width
        active = self.active_providers()
        for pid in PROVIDERS:
            self.query_one(f"#prov-{pid}").set_class(pid not in active, "hidden")
        grid = self.query_one("#providers")
        if len(active) <= 1 or w < 90:
            cols = 1
        elif len(active) >= 3 and w >= 136:
            cols = 3
        else:
            cols = 2
        for n in (1, 2, 3):
            grid.set_class(cols == n, f"cols-{n}")

    def on_resize(self, event):
        self._update_layout(event.size.width)

    def on_mount(self):
        for name in ORDER:
            self.register_theme(make_theme(name))
        self.theme = f"gothack-{self.scheme}"
        t = self.query_one("#waiting", DataTable)
        t.border_title = "SESSIONS // WAITING ON YOU"
        t.add_columns("AGENT", "WAITING", "STATUS", "SESSION", "KIND", "DETAILS")

        cached = load_agent_cache()
        now = time.time()
        for pid, (usage, at) in cached.items():
            if pid in self.state:
                self.state[pid]["usage"] = usage
                self.state[pid]["at"] = at
                self.state[pid]["next_fetch"] = at + USAGE_EVERY

        self._update_layout()
        self.set_interval(SESSIONS_EVERY, self.tick)
        self.set_interval(15, self._maybe_poll)
        self.tick()
        self.refresh_all(force=False)
        self.refresh_agy_sessions()

    def _maybe_poll(self):
        now = time.time()
        if any(now >= self.state[p]["next_fetch"] for p in self.detected):
            self.refresh_all(force=False)

    def action_scheme(self):
        self.scheme = ORDER[(ORDER.index(self.scheme) + 1) % len(ORDER)]
        self.theme = f"gothack-{self.scheme}"
        self.settings["scheme"] = self.scheme
        save_prefs("gotagents", self.settings)
        self.render_all()

    def action_toggle_api(self):
        self.settings["hide_api"] = not self.settings.get("hide_api")
        save_prefs("gotagents", self.settings)
        self.render_all()
        if not self.settings["hide_api"]:
            self.refresh_all(force=False, api_only=True)

    def action_toggle_all(self):
        self.settings["show_all"] = not self.settings.get("show_all")
        save_prefs("gotagents", self.settings)
        self._update_layout()
        self.render_all()

    def action_refresh(self):
        self.detected = detect_providers()
        self._update_layout()
        self.refresh_all(force=True)
        self.refresh_agy_sessions()

    def _fetch_one(self, pid: str, force: bool, api_only: bool, hide_api: bool) -> dict:
        now = time.time()
        st = dict(self.state[pid])
        need_usage = (not api_only) and (force or now >= st["next_fetch"])
        if pid == "claude":
            if need_usage and (gotclaude.CLAUDE_DIR / ".credentials.json").exists():
                limited = False
                try:
                    st["usage"], st["at"], st["err"] = gotclaude.fetch_usage(), time.time(), ""
                    save_agent_cache("claude", st["usage"], st["at"])
                except urllib.error.HTTPError as e:
                    limited = e.code == 429
                    st["err"] = "token expired — open claude to refresh" if e.code == 401 else f"HTTP {e.code} {e.reason}"
                except Exception as e:
                    st["err"] = str(e)
                st["delay"] = gotclaude.next_delay(st["delay"], limited)
                st["next_fetch"] = time.time() + (st["delay"] or USAGE_EVERY)
                if limited:
                    st["err"] = f"rate limited, retry in {gotclaude.fmt_dur(st['delay'])}"
            key = None if hide_api else gotclaude.admin_key()
            try:
                st["api"] = (gotclaude.key_problem(key) or gotclaude.fetch_api_cost(key, datetime.now(timezone.utc))) if key else None
            except urllib.error.HTTPError as e:
                try:
                    st["api"] = f"HTTP {e.code}: {json.load(e)['error']['message']}"
                except Exception:
                    st["api"] = f"HTTP {e.code}"
            except Exception as e:
                st["api"] = f"failed: {e}"

        elif pid == "agy":
            if need_usage:
                try:
                    st["usage"], st["at"], st["err"] = fetch_agy_usage(), time.time(), ""
                    save_agent_cache("agy", st["usage"], st["at"])
                except Exception as e:
                    st["err"] = str(e)
                st["next_fetch"] = time.time() + USAGE_EVERY

        elif pid == "openai":
            if need_usage and (codex_dir() / "auth.json").exists():
                limited = False
                try:
                    st["usage"], st["at"], st["err"] = fetch_codex_usage(), time.time(), ""
                    save_agent_cache("openai", st["usage"], st["at"])
                except urllib.error.HTTPError as e:
                    limited = e.code == 429
                    st["err"] = "token expired — run `codex login` to refresh" if e.code == 401 else f"HTTP {e.code} {e.reason}"
                except Exception as e:
                    st["err"] = str(e)
                st["delay"] = gotclaude.next_delay(st["delay"], limited)
                st["next_fetch"] = time.time() + (st["delay"] or USAGE_EVERY)
                if limited:
                    st["err"] = f"rate limited, retry in {gotclaude.fmt_dur(st['delay'])}"
            key = None if hide_api else openai_admin_key()
            try:
                st["api"] = (openai_key_problem(key) or fetch_openai_api_cost(key, datetime.now(timezone.utc))) if key else None
            except urllib.error.HTTPError as e:
                try:
                    st["api"] = f"HTTP {e.code}: {json.load(e)['error']['message']}"
                except Exception:
                    st["api"] = f"HTTP {e.code}"
            except Exception as e:
                st["api"] = f"failed: {e}"
        return st

    @work(thread=True, exclusive=True, group="usage")
    def refresh_all(self, force: bool = False, api_only: bool = False):
        hide_api = bool(self.settings.get("hide_api"))
        pids = list(self.detected)
        if not pids:
            return
        with ThreadPoolExecutor(max_workers=len(pids)) as pool:
            futs = {pool.submit(self._fetch_one, pid, force, api_only, hide_api): pid for pid in pids}
            for fut, pid in futs.items():
                self.call_from_thread(self._apply_results, {pid: fut.result()})

    def _apply_results(self, results: dict[str, dict]):
        for pid, st in results.items():
            self.state[pid] = st
        self.render_all()

    @work(thread=True, exclusive=True, group="agy_sessions")
    def refresh_agy_sessions(self):
        if "agy" not in self.detected:
            return
        rows = fetch_agy_sessions()
        self.call_from_thread(self._apply_agy_sessions, rows)

    def _apply_agy_sessions(self, rows: list[dict]):
        self.agy_sessions_cache = rows
        self._last_agy_sess = time.time()
        self._render_sessions()

    def color(self, pct: float) -> str:
        p = PALETTES[self.scheme]
        return p["bad"] if pct >= 80 else p["warn"] if pct >= 50 else p["fg"]

    def _render_claude(self, panel: Static, cw: int, now: datetime):
        p = PALETTES[self.scheme]
        st = self.state["claude"]
        d = st["usage"] or {}
        plan = d.get("_plan", "")
        panel.border_title = f"CLAUDE  //  {plan}" if plan else "CLAUDE"
        if "claude" not in self.detected:
            panel.update(f"[{p['dim']}]not detected — {PROVIDER_HINTS['claude']}[/]")
            return
        lines = render_limits_block(gotclaude.limits(d), cw, self.color, p["dim"], now)
        if not lines and not st["err"]:
            lines = [f"[{p['dim']}]waiting for first fetch...[/]"]
        narrow = cw < 46
        sep = "\n" if narrow else "  "
        c = gotclaude.credits(d)
        lines.append("")
        if c:
            pct = c[0] / c[1] * 100 if c[1] else 0
            lines.append(
                f"[bold]CREDITS[/]{sep}[{self.color(pct)}]${c[0]:,.2f} / ${c[1]:,.2f}"
                f"{sep}{gotclaude.bar(pct, max(10, cw) if narrow else 12)}[/]"
            )
        else:
            lines.append(f"[bold]CREDITS[/]  [{p['dim']}]off[/]")
        if not self.settings.get("hide_api"):
            api = (f"[{p['dim']}]set ANTHROPIC_ADMIN_KEY[/]" if st["api"] is None
                   else f"[{p['bad']}]{st['api']}[/]" if isinstance(st["api"], str)
                   else f"${st['api']:,.2f} this month")
            lines.append(f"[bold]API[/]{sep if narrow else '      '}{api}")
        brows = (d.get("seven_day_breakdown") or {}).get("rows") or []
        if brows:
            lines.append("")
            for r in brows:
                if narrow:
                    lines.append(f"{r['display_name']}  {r['percent']}% [{p['dim']}]({r['percent_of_limit']}% of limit)[/]")
                else:
                    lines.append(f"{r['display_name']:<14} {gotclaude.bar(r['percent'], 10)} {r['percent']:3d}% [{p['dim']}]({r['percent_of_limit']}%)[/]")
        if st["err"]:
            lines.append(f"[{p['bad']}]{st['err']}[/]")
        panel.update("\n".join(lines))

    def _render_agy(self, panel: Static, cw: int, now: datetime):
        p = PALETTES[self.scheme]
        st = self.state["agy"]
        d = st["usage"] or {}
        plan = agy_plan(d)
        panel.border_title = f"GOOGLE // AGY  //  {plan}" if plan else "GOOGLE // AGY"
        if "agy" not in self.detected:
            panel.update(f"[{p['dim']}]not detected — {PROVIDER_HINTS['agy']}[/]")
            return
        lines = render_limits_block(agy_limits(d), cw, self.color, p["dim"], now)
        if not lines and not st["err"]:
            lines = [f"[{p['dim']}]fetching via `agy usage --json`...[/]"]
        cred = agy_credits(d)
        if cred:
            lines.append("")
            lines.append(f"[bold]AI CREDITS[/]  {cred}")
        if st["err"]:
            lines.append(f"[{p['bad']}]{st['err']}[/]")
        panel.update("\n".join(lines))

    def _render_openai(self, panel: Static, cw: int, now: datetime):
        p = PALETTES[self.scheme]
        st = self.state["openai"]
        d = st["usage"] or {}
        plan = d.get("plan_type") or ""
        panel.border_title = f"OPENAI // CODEX  //  {plan}" if plan else "OPENAI // CODEX"
        if "openai" not in self.detected:
            panel.update(f"[{p['dim']}]not detected — {PROVIDER_HINTS['openai']}[/]")
            return
        lines = render_limits_block(codex_limits(d), cw, self.color, p["dim"], now)
        if not lines and not st["err"]:
            if (codex_dir() / "auth.json").exists():
                lines = [f"[{p['dim']}]waiting for first fetch...[/]"]
            else:
                lines = [f"[{p['dim']}]API-only (run `codex login` for ChatGPT plan limits)[/]"]
        cred = codex_credits(d)
        if cred:
            lines.append("")
            lines.append(f"[bold]CREDITS[/]  {cred}")
        if not self.settings.get("hide_api"):
            narrow = cw < 46
            sep = "\n" if narrow else "      "
            api = (f"[{p['dim']}]set OPENAI_ADMIN_KEY[/]" if st["api"] is None
                   else f"[{p['bad']}]{st['api']}[/]" if isinstance(st["api"], str)
                   else f"${st['api']:,.2f} this month")
            lines.append(f"[bold]API[/]{sep}{api}")
        if st["err"]:
            lines.append(f"[{p['bad']}]{st['err']}[/]")
        panel.update("\n".join(lines))

    def render_all(self):
        now = datetime.now(timezone.utc)
        for pid, fn in (("claude", self._render_claude), ("agy", self._render_agy), ("openai", self._render_openai)):
            panel = self.query_one(f"#prov-{pid}", Static)
            if not panel.has_class("hidden"):
                fn(panel, panel.content_size.width, now)
        self.render_status()

    def render_status(self):
        p = PALETTES[self.scheme]
        now = time.time()
        chips = []
        for pid in self.active_providers():
            st = self.state[pid]
            label = {"claude": "CLAUDE", "agy": "AGY", "openai": "OPENAI"}[pid]
            if pid not in self.detected:
                chips.append(f"[{p['dim']}]{label}: off[/]")
            elif st["err"]:
                chips.append(f"[{p['bad']}]{label}: err[/]")
            elif st["at"]:
                chips.append(f"{label}: {gotclaude.fmt_dur(now - st['at'])} ago")
            else:
                chips.append(f"[{p['dim']}]{label}: ...[/]")
        mode = "all" if self.settings.get("show_all") else "detected"
        self.query_one("#status", Static).update(f"GOTAGENTS ({mode})  //  " + "  •  ".join(chips))

    def selected(self) -> dict | None:
        t = self.query_one("#waiting", DataTable)
        if not t.row_count:
            return None
        return self.sessions.get(t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value)

    def on_data_table_row_selected(self, event):
        s = self.sessions.get(event.row_key.value)
        if s:
            res = focus_agent_session(s)
            msg = {"window": "terminal raised", "web": "opened in browser", "resumed": "resumed in new terminal"}.get(res, "no window or web link")
            self.notify(f"[{s['provider']}] {s.get('name')}: {msg}")

    def action_web(self):
        s = self.selected()
        raw = (s or {}).get("_raw") or {}
        if s and s.get("provider") == "claude" and raw.get("bridgeSessionId"):
            import webbrowser
            webbrowser.open(f"https://claude.ai/code/{raw['bridgeSessionId']}")

    def _collect_sessions(self) -> list[dict]:
        rows: list[dict] = []
        now_ms = int(time.time() * 1000)
        if "claude" in self.detected:
            for cs in gotclaude.waiting_sessions(now_ms):
                rows.append({
                    "provider": "claude",
                    "id": cs.get("sessionId", str(cs.get("pid", ""))),
                    "name": cs.get("name", "?"),
                    "status": cs.get("status", "?"),
                    "kind": cs.get("kind", "cli"),
                    "detail": cs.get("cwd", ""),
                    "_wait": cs["_wait"],
                    "_raw": cs,
                })
        if "agy" in self.detected:
            rows.extend(self.agy_sessions_cache)
        if "openai" in self.detected:
            rows.extend(codex_sessions())
        # Put idle/waiting sessions first (longest wait first), then active/running.
        rows.sort(key=lambda s: (0 if s.get("status") not in ("active", "running") else 1, -s["_wait"]))
        return rows

    def _render_sessions(self):
        t = self.query_one("#waiting", DataTable)
        rows = self._collect_sessions()
        cur = self.selected()
        keep = f"{cur['provider']}:{cur['id']}" if cur else None
        self.sessions = {f"{s['provider']}:{s['id']}": s for s in rows}
        t.clear()
        for key, s in self.sessions.items():
            t.add_row(s["provider"], gotclaude.fmt_dur(s["_wait"]), s.get("status", "?"),
                      s.get("name", "?"), s.get("kind", ""), s.get("detail", ""), key=key)
        if keep in self.sessions:
            t.move_cursor(row=t.get_row_index(keep))
        t.border_title = f"SESSIONS // WAITING ON YOU ({len(rows)})"
        self.render_status()

    def tick(self):
        if "agy" in self.detected and (time.time() - self._last_agy_sess) >= AGY_SESSIONS_EVERY:
            self.refresh_agy_sessions()
        self._render_sessions()


def _selftest():
    # Antigravity usage parsing (real `agy usage --json` shape)
    agy_sample = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                             "remaining_fraction": 0.75, "reset_time": "2026-12-26T18:44:41Z"},
                            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
                             "remaining_fraction": 0.4, "reset_time": "2026-12-26T20:41:31Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0},
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9},
                        ],
                    },
                ],
            },
        },
    }
    al = agy_limits(agy_sample)
    assert [x[0] for x in al] == ["GEMINI 5H", "GEMINI 1W", "CLAUDE/GPT 5H", "CLAUDE/GPT 1W"], al
    assert abs(al[0][1] - 60.0) < 0.01 and abs(al[1][1] - 25.0) < 0.01
    assert abs(al[2][1] - 0.0) < 0.01 and abs(al[3][1] - 10.0) < 0.01

    # Antigravity conversations parsing
    conv_text = (
        "Saved conversations: 2 (total 4.1 MB)\n\n"
        "ID                                    SIZE    MODIFIED          STATUS  TITLE\n"
        "15dc99d3-30be-4f06-a44c-c1759a8a50cf  3.3 MB  2026-12-26 10:45  active  Build Got Agents\n"
        "aaaa1111-2222-3333-4444-555566667777  800 KB  2026-12-26 10:15  idle    Fix login bug\n"
    )
    now_ts = datetime(2026, 12, 26, 10, 50).timestamp()
    convs = parse_agy_conversations(conv_text, now_ts=now_ts)
    assert len(convs) == 2
    assert convs[0]["status"] == "active" and convs[0]["name"] == "Build Got Agents" and convs[0]["_wait"] == 300
    assert convs[1]["status"] == "idle" and convs[1]["name"] == "Fix login bug" and convs[1]["_wait"] == 2100

    # OpenAI / Codex usage parsing
    codex_sample = {
        "plan_type": "plus",
        "rate_limit": {
            "primary_window": {"used_percent": 12, "limit_window_seconds": 18000, "reset_after_seconds": 3600},
            "secondary_window": {"used_percent": 45, "limit_window_seconds": 604800, "reset_at": 1798300000},
        },
        "additional_rate_limits": [
            {"id": "codex-spark", "title": "Codex Spark", "primary_window": {"used_percent": 8, "limit_window_seconds": 18000}}
        ],
        "credits": {"has_credits": True, "unlimited": False, "balance": 14.5},
    }
    cl = codex_limits(codex_sample, now_ts=1798200000)
    assert [x[0] for x in cl] == ["5H SESSION", "1W ALL MODELS", "5H CODEX SPARK"], cl
    assert cl[0][1] == 12.0 and cl[1][1] == 45.0 and cl[2][1] == 8.0
    assert codex_credits(codex_sample) == "$14.50 remaining"
    assert codex_credits({"credits": {"unlimited": True}}) == "unlimited"
    assert openai_key_problem("sk-proj-abc") and not openai_key_problem("sk-admin-xyz")
    print("gotagents selftest ok")


def main():
    if "--focus" in sys.argv:
        sys.exit(gotclaude._focus_child(int(sys.argv[sys.argv.index("--focus") + 1])))
    if "--selftest" in sys.argv:
        return _selftest()
    scheme = sys.argv[sys.argv.index("--theme") + 1] if "--theme" in sys.argv else load_prefs("gotagents").get("scheme", "phosphor")
    GotAgents(scheme if scheme in PALETTES else "phosphor").run()


if __name__ == "__main__":
    main()
