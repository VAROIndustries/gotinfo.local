"""gothack — gotinfo.local dressed up as the monitor in a hacker movie.

Same live data as gotinfo.py (ETW per-process bytes, psutil sockets, NIC rates),
shown as a phosphor-green "NETSEC TERMINAL": boot sequence, intercept log of real
connections opening/closing, a target-lock panel on the top talker, a data
rain column whose speed follows your actual throughput, and gotsys's CPU / RAM /
GPU / disk / network graphs across the top.

  python gothack.py              boot sequence, then the terminal
  python gothack.py --no-boot    straight in
  python gothack.py --theme amber|ice|cyberpunk|2077|phosphor|mcrn|unn|belter|proto
Keys: same as gotinfo (1/2/s/c/Enter/a/r/q) plus t = cycle theme (or click Theme in the footer), v = hide/show vitals.

mcrn, unn, belter and proto are Expanse skins: besides the colours they re-word the terminal as a ship
console (SHIP table), round the panel borders and slow the rain column to a star drift.
"""
from __future__ import annotations

import math
import platform
import random
import socket
import sys
import time
from collections import defaultdict
from datetime import datetime

import psutil
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import DataTable, Footer, RichLog, Sparkline, Static, TabbedContent, TabPane

import gotinfo
import gotsys
import gpuwin
from gotsys import GpuReader, _summary, fmt_pct, gpu_stats, pinned
from gotinfo import GotInfo, DetailScreen, fmt_bytes, fmt_rate, is_admin, pname, proto_of, rdns
from gotinfo import ORDER, PALETTES, make_theme, use_scheme  # noqa: F401  (gotclaude imports these from here)

# Ship-console wording for the Expanse skins (palettes with a "ship" tag). Keys are the hacker-theme
# strings they replace; GotHack.w() does the lookup, so a string missing here simply stays as it is.
SHIP = {
    "SYSTEM VITALS": "SHIP STATUS", "◎ TARGET LOCK": "◇ TACTICAL", "INTERCEPT LOG": "COMMS // TIGHTBEAM",
    "SUBJECT DOSSIER": "CONTACT PROFILE",
    "NODE": "VESSEL", "PRIV": "CLEARANCE", "ROOT": "COMMAND", "USER": "CREW",
    "ETW HOOKED": "SENSORS ACTIVE", "ETW OFFLINE": "SENSORS PASSIVE",
    "NO TARGET. SCANNING...": "NO CONTACT. SCANNING...", "TOP TALKER": "PRIMARY CONTACT",
    "SOCKET TABLE ACQUIRED": "CHANNELS ACQUIRED",
    # boot sequence
    "ESTABLISHING SECURE SHELL": "REACTOR START-UP", "OK": "NOMINAL", "ENUMERATING INTERFACES": "COMMS ARRAYS",
    "CPU CORES": "FLIGHT COMPUTER CORES", "PHYSICAL MEMORY": "CORE MEMORY", "GPU ADAPTERS": "GRAPHICS CORES",
    "PRIVILEGE LEVEL": "CLEARANCE LEVEL", "USER (RESTRICTED)": "CREW (RESTRICTED)",
    "KERNEL ETW HOOK": "PACKET SENSORS", "ATTACHED": "ONLINE", "DENIED": "OFFLINE",
    "SOCKET TABLE": "OPEN CHANNELS", "PROCESS TABLE": "ACTIVE SYSTEMS",
    "DECRYPTING": "DRIVE SPIN-UP", "ACCESS GRANTED": "ALL SYSTEMS NOMINAL",
}
SHIP_LOGO = "\n".join(("─" * 56, "", "G   O   T   I   N   F   O".center(56).rstrip(), "", "─" * 56))  # thin, wide-set type

LOGO = r"""
 ██████╗  ██████╗ ████████╗██╗███╗   ██╗███████╗ ██████╗
██╔════╝ ██╔═══██╗╚══██╔══╝██║████╗  ██║██╔════╝██╔═══██╗
██║  ███╗██║   ██║   ██║   ██║██╔██╗ ██║█████╗  ██║   ██║
██║   ██║██║   ██║   ██║   ██║██║╚██╗██║██╔══╝  ██║   ██║
╚██████╔╝╚██████╔╝   ██║   ██║██║ ╚████║██║     ╚██████╔╝
 ╚═════╝  ╚═════╝    ╚═╝   ╚═╝╚═╝  ╚═══╝╚═╝      ╚═════╝
""".strip("\n")

RESTART_EVERY = 20 * 60  # seconds; long runs bloat (ledger, closed-port rows, caches) and slow down

GLYPHS = "0123456789ABCDEF"
GLITCH = "▓▒░#%&@$"


def local_ip() -> str:
    """The address the default route would use (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def link_key(c):
    """Stable identity for a socket in the intercept log; None for sockets not worth logging."""
    if not c.pid:  # pid 0 = TIME_WAIT leftovers on Windows; just noise
        return None
    if c.raddr:
        return (c.pid, proto_of(c), c.laddr.port, c.raddr.ip, c.raddr.port)
    if c.status == "LISTEN":
        return (c.pid, "TCP", c.laddr.port, "", 0)
    return None


def diff_links(prev: set, cur: set) -> tuple[list, list]:
    return sorted(cur - prev), sorted(prev - cur)


def rain_speed(rate: float) -> float:
    """Bytes/s -> chance a rain column advances per frame: 0.15 idle, ~1.0 at 100 MB/s."""
    return 0.15 + 0.85 * min(1.0, math.log10(1 + rate) / 8)


def glitch(s: str, rng=random) -> str:
    chars = list(s)
    for _ in range(rng.randint(1, 3)):
        i = rng.randrange(len(chars))
        if chars[i] != " ":
            chars[i] = rng.choice(GLITCH)
    return "".join(chars)


# ── widgets ──────────────────────────────────────────────────────────────────

class Rain(Widget):
    """Falling hex columns. Speed tracks live NIC throughput (app.rain_rate).

    On an Expanse skin the same columns draw as a slow star drift: one mote per column, no hex trail.
    """

    def on_mount(self):
        self.heads, self.trails, self.cells = [], [], []
        self.set_interval(1 / 12, self.step)

    def on_resize(self, _):
        w, h = self.size.width, max(self.size.height, 1)
        self.heads = [random.randint(-h, h) for _ in range(w)]
        self.trails = [random.randint(4, max(5, h // 2)) for _ in range(w)]
        self.cells = [[random.choice(GLYPHS) for _ in range(w)] for _ in range(h)]

    def step(self):
        if not self.heads:
            return
        h = len(self.cells)
        p = rain_speed(getattr(self.app, "rain_rate", 0.0))
        if self.app.ship:
            p *= 0.3  # stars drift, they don't pour
        for x in range(len(self.heads)):
            if random.random() < p:
                self.heads[x] += 1
                if 0 <= self.heads[x] < h:
                    self.cells[self.heads[x]][x] = random.choice(GLYPHS)
                if self.heads[x] - self.trails[x] > h:
                    self.heads[x] = random.randint(-h, 0)
                    self.trails[x] = random.randint(4, max(5, h // 2))
        for _ in range(3):  # a little shimmer inside the trails
            y, x = random.randrange(h), random.randrange(len(self.heads))
            self.cells[y][x] = random.choice(GLYPHS)
        self.refresh()

    def render(self):
        pal = PALETTES[self.app.scheme]
        ship = self.app.ship
        out = Text(no_wrap=True, overflow="crop")
        for y, row in enumerate(self.cells):
            for x, ch in enumerate(row):
                d = self.heads[x] - y
                if ship:
                    if d == 0:
                        out.append("+" if x % 4 == 0 else "·", style=f"bold {pal['hot']}")
                    elif d == 1:
                        out.append("·", style=pal["dim"])  # one-cell wake, so the drift reads as motion
                    else:
                        out.append(" ")
                elif d == 0:
                    out.append(ch, style=f"bold {pal['hot']}")
                elif 0 < d < self.trails[x]:
                    out.append(ch, style=pal["fg"] if d < self.trails[x] // 2 else pal["dim"])
                else:
                    out.append(" ")
            if y < len(self.cells) - 1:
                out.append("\n")
        return out


class BootScreen(Screen):
    """Typewriter boot sequence built from real facts about this machine. Any key skips."""

    CSS = """
    BootScreen { background: $background; align: center middle; }
    #boot { width: auto; max-width: 100%; height: auto; color: $foreground; padding: 1 2; }
    """

    def __init__(self, lines: list[str]):
        super().__init__()
        self.lines, self.shown, self.done_at = lines, 0, None

    def compose(self) -> ComposeResult:
        yield Static(id="boot")

    def on_mount(self):
        self.set_interval(0.12, self.advance)

    def advance(self):
        if self.shown < len(self.lines):
            self.shown += 1
        elif self.done_at is None:
            self.done_at = time.monotonic()
        elif time.monotonic() - self.done_at > 1.2:
            self.app.pop_screen()
            return
        pal = PALETTES[self.app.scheme]
        body = "\n".join(self.lines[: self.shown])
        if self.done_at is not None and int(time.monotonic() * 4) % 2 == 0:
            edge = "" if self.app.ship else "▓▓"
            body += f"\n\n[reverse bold {pal['fg']}]  {edge}  {self.app.w('ACCESS GRANTED')}  {edge}  [/]"
        elif self.shown < len(self.lines):
            body += " █"
        self.query_one("#boot", Static).update(body)

    def on_key(self, event):
        event.stop()
        self.app.pop_screen()

    def on_click(self):
        self.app.pop_screen()


class HackDetail(DetailScreen):
    """Process details as a "subject dossier"."""

    def on_mount(self, event):
        event.prevent_default()  # replaces DetailScreen.on_mount (Textual would otherwise run both)
        box = self.query_one("#detail")
        box.border_title = f"{self.app.w('SUBJECT DOSSIER')} // PID {self.pid}"  # t is inert under a modal: no re-title needed
        box.border_subtitle = "ESC TO CLOSE"
        self.query_one("#dflows", DataTable).add_columns(
            "PROTO", "LOCAL", "REMOTE", "HOST", "STATE", "▼/S", "▲/S", "▼ Σ", "▲ Σ")
        self.refresh_detail()
        self.set_interval(gotinfo.REFRESH, self.refresh_detail)

    def refresh_detail(self):
        super().refresh_detail()
        t = self.query_one("#dflows", DataTable)
        for i in range(t.row_count):
            row = t.get_row_at(i)
            if row[2] != "*" and row[3] in ("", "-"):
                t.update_cell_at((i, 3), "NO PTR" if row[3] == "-" else "TRACING" + "." * (int(time.monotonic()) % 4))
            t.update_cell_at((i, 4), str(row[4]).upper())


# ── app ──────────────────────────────────────────────────────────────────────

CSS = """
Screen { background: $background; color: $foreground; }
#topbar { height: 1; background: $primary; color: $background; text-style: bold; padding: 0 1; }
#banner { background: $error; color: #ffffff; text-style: bold; padding: 0 1; height: auto; }
#vitals { height: 12; border: heavy $secondary; border-title-color: $foreground; padding: 0 1;
          grid-size: 4 2; grid-gutter: 0 2; }
.vital { height: 5; }
.vital Static { height: 1; }
.vital Sparkline { height: 4; }
Sparkline > .sparkline--max-color { color: $foreground; }
Sparkline > .sparkline--min-color { color: $secondary; }
.hot > .sparkline--max-color { color: $warning; }
#main { height: 1fr; }
#left { width: 1fr; }
#right { width: 52; }
#target { height: 9; border: heavy $warning; border-title-color: $warning; padding: 0 1; }
#intercept { height: 1fr; border: heavy $secondary; border-title-color: $foreground; background: $background;
             scrollbar-size-vertical: 1; overflow-x: hidden; }
#rain { width: 14; border-left: vkey $secondary; }
TabbedContent { height: 1fr; }
Tabs { background: $background; }
Tab { color: $secondary; }
Tab.-active { background: $primary; color: $background; text-style: bold; }
Tab:hover { color: $foreground; }
DataTable { height: 1fr; background: $background; scrollbar-size-vertical: 1; }
DataTable > .datatable--header { background: $panel; color: $foreground; text-style: bold; }
DataTable > .datatable--cursor { background: $primary; color: $background; text-style: bold; }
DataTable > .datatable--hover { background: $panel; }
Footer { background: $panel; }
FooterKey { background: $panel; color: $secondary; }
FooterKey .footer-key--key { background: $primary; color: $background; }
DetailScreen { align: center middle; background: $background 70%; }
#detail { width: 95%; height: 90%; border: double $primary; border-title-color: $foreground;
          border-subtitle-color: $secondary; background: $background; padding: 0 1; }
#dinfo { height: auto; color: $foreground; }
Toast { background: $panel; color: $foreground; border-left: tall $primary; }
/* Expanse skins: the app carries class "ship". Thin round panels, a quiet top bar, open star gutter. */
.ship #topbar { background: $panel; color: $foreground; }
.ship #vitals, .ship #intercept { border: round $secondary; }
.ship #target { border: round $warning; }
.ship #detail { border: round $primary; }
.ship #rain { border-left: none; }
"""


class GotHack(GotInfo):
    TITLE = "gothack"
    PREFS = "gothack"
    CSS = CSS
    BINDINGS = GotInfo.BINDINGS + [Binding("v", "vitals", "Vitals")]  # t = Theme comes from GotInfo

    def __init__(self, boot: bool = True, scheme: str = "phosphor", prefs: dict | None = None):
        super().__init__()
        self.boot, self.scheme = boot, scheme if scheme in PALETTES else "phosphor"
        self.prefs.update(prefs or {})  # GotInfo loaded the saved prefs; a restart's live state wins
        self.sort = self.prefs.get("sort", 0)
        self.hide_closed = self.prefs.get("hide_closed", False)
        self.t0 = time.monotonic()
        self.host = platform.node().upper() or "LOCALHOST"
        self.ip = local_ip()
        self.links: set | None = None
        self.rain_rate = 0.0
        self.blink = False
        # System vitals, sampled the same way gotsys does (DXGI + PDH for GPUs, nvidia-smi for temp/power).
        try:
            self.gpus = gpuwin.adapters()
        except Exception:
            self.gpus = []
        try:
            self.pdh = gpuwin.PdhGpu() if self.gpus else None
        except OSError:
            self.pdh = None
        self.smi = GpuReader() if any(a["vendor"] == "NVIDIA" for a in self.gpus) else None
        self.vitals = (["ram", "cpu"] + [f"g{i}" for i in range(len(self.gpus))]
                       + (["vram"] if len(self.gpus) == 1 else []) + ["dr", "dw", "nd", "nu"])
        self.vhist = {k: [0.0] * gotinfo.HISTORY for k in self.vitals}
        self.disk_prev = psutil.disk_io_counters()
        psutil.cpu_percent()  # prime: the first call always returns 0

    # ── skin ──
    @property
    def ship(self) -> str:
        """The current Expanse skin's console tag ("MCRN // TACTICAL OPS"); "" on the hacker themes."""
        return PALETTES[self.scheme].get("ship", "")

    def w(self, s: str) -> str:
        """A label in the current skin's wording."""
        return SHIP.get(s, s) if self.ship else s

    def banner(self) -> str:
        why = (self.trace.error or "not elevated").upper()
        if self.ship:
            return f"⚠ CREW CLEARANCE — PER-PROCESS SENSORS OFFLINE ({why}). PRESS \\[A] FOR COMMAND CLEARANCE"
        return f"⚠ RESTRICTED ACCESS — PER-PROCESS TELEMETRY OFFLINE ({why}). PRESS \\[A] TO ESCALATE PRIVILEGES"

    def apply_skin(self):
        """Colours, plus the chrome that differs per skin: the "ship" CSS class, panel titles and the banner."""
        use_scheme(self, self.scheme)
        self.set_class(bool(self.ship), "ship")
        self.query_one("#vitals").border_title = self.w("SYSTEM VITALS")
        self.query_one("#target").border_title = self.w("◎ TARGET LOCK")
        self.query_one("#intercept").border_title = self.w("INTERCEPT LOG")
        for b in self.query("#banner"):
            b.update(self.banner())

    def compose(self) -> ComposeResult:
        yield Static(id="topbar")
        if not self.traced:
            yield Static(self.banner(), id="banner")
        with Grid(id="vitals"):
            for k in self.vitals:
                # Net cells keep gotinfo's ids (hdr-down/sp-down...) so GotInfo.tick still finds them.
                lb, sp = {"nd": ("hdr-down", "sp-down"), "nu": ("hdr-up", "sp-up")}.get(k, (f"lb-{k}", f"sp-{k}"))
                with Vertical(classes="vital"):
                    yield Static(id=lb)
                    yield Sparkline([], id=sp, summary_function=_summary, classes="hot" if k in ("dw", "nu") else "")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                with TabbedContent(initial="procs"):
                    with TabPane("PROCESSES [1]", id="procs"):
                        yield DataTable(id="tprocs", cursor_type="row")
                    with TabPane("PORTS [2]", id="ports"):
                        yield DataTable(id="tports", cursor_type="row")
            with Vertical(id="right"):
                yield Static(id="target")
                yield RichLog(id="intercept", markup=True, wrap=False, max_lines=800)
            yield Rain(id="rain")
        yield Footer()

    def on_mount(self, event):
        event.prevent_default()  # replaces GotInfo.on_mount (Textual would otherwise run both)
        self.apply_skin()
        self.query_one("#vitals").styles.grid_size_columns = (len(self.vitals) + 1) // 2
        self.query_one("#tprocs", DataTable).add_columns("PID", "PROCESS", "▼/S", "▲/S", "▼ Σ", "▲ Σ", "LINKS")
        self.query_one("#tports", DataTable).add_columns("PROTO", "LOCAL", "STATE", "PID", "PROCESS", "▼/S", "▲/S", "▼ Σ", "▲ Σ")
        self.query_one("#vitals").display = self.prefs.get("vitals", True)
        if self.prefs.get("tab"):
            self.action_tab(self.prefs["tab"])
        self.tick()
        self.set_interval(gotinfo.REFRESH, self.tick)
        self.set_timer(RESTART_EVERY, self.restart)
        if self.boot:
            self.push_screen(BootScreen(self.boot_lines()))

    # ── boot ──
    def boot_lines(self) -> list[str]:
        pal, w = PALETTES[self.scheme], self.w
        ok, bad = f"[bold {pal['fg']}]", f"[bold {pal['bad']}]"

        def row(label, value, good=True):
            label = w(label)
            return f"> {label} {'.' * max(2, 38 - len(label))} {ok if good else bad}{value}[/]"

        nics = [(n, a.address) for n, addrs in psutil.net_if_addrs().items() for a in addrs
                if a.family == socket.AF_INET and not a.address.startswith("127.")]
        lines = [f"[bold {pal['fg']}]{SHIP_LOGO if self.ship else LOGO}[/]", "",
                 f"[{pal['dim']}]{self.ship or 'NETSEC TERMINAL'} // VARØ INDUSTRIES // {datetime.now():%Y-%m-%d %H:%M:%S}[/]", "",
                 row("ESTABLISHING SECURE SHELL", w("OK")),
                 row("NODE", f"{self.host} ({platform.system().lower()}/{platform.machine().lower()})"),
                 row("ENUMERATING INTERFACES", f"{len(nics)} FOUND")]
        lines += [f">    [{pal['dim']}]{n[:22]:<22}[/] {ip}" for n, ip in nics[:6]]
        vm = psutil.virtual_memory()
        lines += [row("CPU CORES", f"{psutil.cpu_count() or '?'} ONLINE"),
                  row("PHYSICAL MEMORY", f"{vm.total / 2**30:.1f} G"),
                  row("GPU ADAPTERS", f"{len(self.gpus)} FOUND", bool(self.gpus))]
        lines += [f">    [{pal['dim']}]{('iGPU' if g['integrated'] else g['vendor']):<22}[/] {g['name'][:40]}" for g in self.gpus]
        lines += [row("PRIVILEGE LEVEL", w("ROOT" if is_admin() else "USER (RESTRICTED)"), is_admin()),
                  row("KERNEL ETW HOOK", w("ATTACHED" if self.traced else "DENIED"), self.traced),
                  row("SOCKET TABLE", f"{len(self.conns)} ENTRIES"),
                  row("PROCESS TABLE", f"{len(psutil.pids())} ENTRIES")]
        full, empty = ("━", "─") if self.ship else ("█", "░")
        for pct in (12, 37, 61, 88, 100):
            n = pct * 24 // 100
            lines.append(f"> {w('DECRYPTING')} [{pal['fg']}]{full * n}{empty * (24 - n)}[/] {pct:>3}%")
        return lines

    # ── data ──
    def tick(self):
        super().tick()
        pal = PALETTES[self.scheme]
        down, up = self.hist_down[-1], self.hist_up[-1]
        self.rain_rate = down + up
        self.update_vitals(down, up)
        self.update_topbar()
        self.update_target()
        self.update_intercept()

    def update_vitals(self, down: float, up: float):
        pal = PALETTES[self.scheme]
        dim = pal["dim"]
        now = time.monotonic()
        dt = max(now - getattr(self, "vprev_t", now - gotinfo.REFRESH), 1e-3)
        self.vprev_t = now
        cpu = psutil.cpu_percent()
        vm = psutil.virtual_memory()
        disk = psutil.disk_io_counters()
        dr = dw = 0.0
        if disk and self.disk_prev:
            dr = max(0.0, (disk.read_bytes - self.disk_prev.read_bytes) / dt)
            dw = max(0.0, (disk.write_bytes - self.disk_prev.write_bytes) / dt)
        self.disk_prev = disk
        freq = psutil.cpu_freq()
        vals = {"cpu": cpu, "ram": vm.percent, "dr": dr, "dw": dw, "nd": down, "nu": up}
        lbl = {"cpu": f"[b]CPU[/] {cpu:.0f}%  [{dim}]{f'{freq.current / 1000:.2f} GHZ' if freq else ''}[/]",
               "ram": f"[b]RAM[/] {vm.percent:.0f}%  [{dim}]{vm.used / 2**30:.1f}/{vm.total / 2**30:.1f} G[/]"}
        pdh = self.pdh.read() if self.pdh else {}
        smi = self.smi.latest if self.smi else None
        for i, a in enumerate(self.gpus):
            st = gpu_stats(a, pdh.get(a["luid"]), smi if a["vendor"] == "NVIDIA" else None)
            tail = f"{st['mem'] / 2**30:.1f}/{st['mem_total'] / 2**30:.1f} G"
            if st["temp"] is not None:
                tail += f" {st['temp']:.0f}°C"
            if st["power"] is not None:
                tail += f" {st['power']:.0f} W"
            kind = "IGPU" if a["integrated"] else a["vendor"].upper()
            vals[f"g{i}"], lbl[f"g{i}"] = st["util"], f"[b]{kind}[/] {fmt_pct(st['util'])}  [{dim}]{tail}[/]"
            if len(self.gpus) == 1:
                vals["vram"] = st["mem_pct"]
                lbl["vram"] = (f"[b]{'SHARED' if a['integrated'] else 'VRAM'}[/] {fmt_pct(st['mem_pct'])}  "
                               f"[{dim}]{st['mem'] / 2**30:.1f}/{st['mem_total'] / 2**30:.1f} G[/]")
        for k in self.vitals:
            self.vhist[k] = self.vhist[k][1:] + [vals.get(k) or 0.0]
        tot_d = self.nic_prev.bytes_recv - self.nic0.bytes_recv
        tot_u = self.nic_prev.bytes_sent - self.nic0.bytes_sent
        for k, v, name in (("dr", dr, "DISK R"), ("dw", dw, "DISK W")):
            lbl[k] = f"[b]{name}[/] {fmt_bytes(v)}/s  [{dim}]PEAK {fmt_bytes(max(self.vhist[k]))}[/]"
        lbl["nd"] = f"[b {pal['fg']}]NET ▼[/] {fmt_bytes(down)}/s  [{dim}]Σ {fmt_bytes(tot_d)} PEAK {fmt_bytes(max(self.hist_down))}[/]"
        lbl["nu"] = f"[b {pal['warn']}]NET ▲[/] {fmt_bytes(up)}/s  [{dim}]Σ {fmt_bytes(tot_u)} PEAK {fmt_bytes(max(self.hist_up))}[/]"
        ids = {"nd": ("hdr-down", "sp-down"), "nu": ("hdr-up", "sp-up")}
        for k in self.vitals:
            lb, sp = ids.get(k, (f"lb-{k}", f"sp-{k}"))
            self.query_one(f"#{lb}", Static).update(lbl[k])
            rate = k in ("dr", "dw", "nd", "nu")
            self.query_one(f"#{sp}", Sparkline).data = pinned(self.vhist[k], 0, None if rate else 100)

    def update_topbar(self):
        self.blink = not self.blink
        up = int(time.monotonic() - self.t0)
        w = self.w
        if self.ship:
            title = f"GOTINFO // {self.ship}"  # a ship console doesn't glitch
        else:
            title = "▓▒░ GOTINFO//NETSEC ░▒▓"
            if random.random() < 0.12:
                title = glitch(title)
        mode = w("ETW HOOKED" if self.traced else "ETW OFFLINE")
        self.query_one("#topbar", Static).update(
            f"{title}   {w('NODE')} {self.host}   {self.ip}   {w('PRIV')} {w('ROOT' if is_admin() else 'USER')}   {mode}   "
            f"T+{up // 3600:02}:{up // 60 % 60:02}:{up % 60:02}   {'●' if self.blink else '○'} LIVE")

    def update_target(self):
        pal = PALETTES[self.scheme]
        nconn = defaultdict(int)
        for c in self.conns:
            if c.pid and c.raddr:
                nconn[c.pid] += 1
        live = {pid: r for pid, r in self.pid_rate.items() if r[0] + r[1] >= 1}
        if live:
            pid = max(live, key=lambda k: sum(live[k]))
            mode = self.w("TOP TALKER")
        elif nconn:
            pid = max(nconn, key=nconn.get)
            mode = "MOST LINKS" if not self.traced else "IDLE — MOST LINKS"
        else:
            self.query_one("#target", Static).update(f"[{pal['dim']}]{self.w('NO TARGET. SCANNING...')}[/]")
            return
        rx, tx = self.pid_rate.get(pid, (0, 0))
        trx, ttx = self.pid_tot.get(pid, (0, 0))
        remotes = sorted({c.raddr.ip for c in self.conns if c.pid == pid and c.raddr})
        hosts = [rdns(ip) for ip in remotes[:2]]
        hosts = [h if h and h != "-" else ip for h, ip in zip(hosts, remotes[:2])]
        reticle = "◎" if self.blink else "◉"
        lines = [f"[b {pal['warn']}]{reticle} {pname(pid).upper()}[/]  [{pal['dim']}]PID {pid} · {mode}[/]",
                 f"▼ {fmt_rate(rx) or '0 B/s':<12} ▲ {fmt_rate(tx) or '0 B/s'}",
                 f"[{pal['dim']}]Σ ▼ {fmt_bytes(trx):<10} Σ ▲ {fmt_bytes(ttx)}[/]",
                 f"LINKS {nconn.get(pid, 0)}  ·  REMOTES {len(remotes)}"]
        lines += [f"[{pal['dim']}]→ {h[:44]}[/]" for h in hosts]
        self.query_one("#target", Static).update("\n".join(lines))

    def update_intercept(self):
        pal = PALETTES[self.scheme]
        log = self.query_one("#intercept", RichLog)
        by_key = {}
        for c in self.conns:
            k = link_key(c)
            if k:
                by_key[k] = c
        cur = set(by_key)
        stamp = f"[{pal['dim']}]{datetime.now():%H:%M:%S}[/]"
        if self.links is None:
            self.links = cur
            log.write(f"{stamp} [b {pal['fg']}]{self.w('SOCKET TABLE ACQUIRED')} — {len(cur)} LINKS[/]")
            for k in sorted(cur, key=lambda k: (k[3] == "", k[0]))[:12]:
                log.write(self.link_line(stamp, "◆", k, by_key.get(k), pal["dim"]))
            return
        new, gone = diff_links(self.links, cur)
        self.links = cur
        for k in new[:8]:
            log.write(self.link_line(stamp, "+", k, by_key.get(k), pal["fg"]))
        if len(new) > 8:
            log.write(f"{stamp} [{pal['dim']}]+{len(new) - 8} MORE SUPPRESSED[/]")
        for k in gone[:5]:
            log.write(self.link_line(stamp, "×", k, None, pal["bad"]))
        if len(gone) > 5:
            log.write(f"{stamp} [{pal['dim']}]×{len(gone) - 5} MORE DROPPED[/]")

    @staticmethod
    def link_line(stamp, mark, k, c, color) -> str:
        pid, proto, lport, rip, rport = k
        name = pname(pid)[:14]
        if not rip:
            return f"{stamp} [{color}]{mark} LISTEN {proto} :{lport:<5} {name}[/]"
        host = rdns(rip)
        where = host if host and host != "-" else rip
        return f"{stamp} [{color}]{mark} {proto} {name:<14} → {where[:30]}:{rport}[/]"

    # ── actions ──
    def action_detail(self):
        tc = self.query_one(TabbedContent)
        t = self.query_one(f"#t{tc.active}", DataTable)
        if not t.row_count:
            return
        key = t.coordinate_to_cell_key(t.cursor_coordinate).row_key.value
        pid = int(key) if tc.active == "procs" else int(key.split("|")[2])
        self.push_screen(HackDetail(pid))

    def action_scheme(self):
        self.scheme = ORDER[(ORDER.index(self.scheme) + 1) % len(ORDER)]
        self.apply_skin()
        self.remember(scheme=self.scheme)
        self.notify(f"Theme: {self.scheme}", timeout=1.5)
        self.tick()

    def action_vitals(self):
        v = self.query_one("#vitals")
        v.display = not v.display
        self.remember(vitals=bool(v.display))

    def restart(self):
        """Exit with the current preferences; main() relaunches a fresh app with them."""
        self.exit({"scheme": self.scheme, "sort": self.sort, "hide_closed": self.hide_closed,
                   "vitals": bool(self.query_one("#vitals").display),
                   "tab": self.query_one(TabbedContent).active})

    def on_unmount(self):  # GotInfo.on_unmount (stop ETW) also runs
        if self.smi:
            self.smi.stop()
        if self.pdh:
            self.pdh.close()

    def notify(self, message, *args, **kwargs):
        return super().notify(f">> {str(message).upper()}", *args, **kwargs)


def _selftest():
    assert LOGO.count("\n") == 5 and "[" not in LOGO  # 6 rows; no Rich markup characters
    assert "[" not in SHIP_LOGO + "".join(SHIP.values())  # ship wording goes through Rich markup too
    assert diff_links({1, 2}, {2, 3}) == ([3], [1])
    assert rain_speed(0) == 0.15 and rain_speed(1e12) == 1.0 and 0.15 < rain_speed(1e6) < 1.0
    g = glitch("ABCDEF", random.Random(1))
    assert len(g) == 6 and g != "ABCDEF"
    for name in PALETTES:
        assert make_theme(name).name == f"gothack-{name}"
    print("gothack selftest ok")


def main():
    if "--selftest" in sys.argv:
        gotinfo._selftest()
        _selftest()  # gotsys --selftest covers the GPU/proc readers
        return
    if gotinfo.auto_elevate(GotHack.PREFS):
        return
    scheme = gotinfo.load_prefs(GotHack.PREFS).get("scheme", "phosphor")
    if "--theme" in sys.argv:
        i = sys.argv.index("--theme")
        scheme = sys.argv[i + 1] if i + 1 < len(sys.argv) else scheme
    boot, prefs = "--no-boot" not in sys.argv, None
    while True:
        prefs = GotHack(boot=boot, scheme=(prefs or {}).get("scheme", scheme), prefs=prefs).run()
        if not prefs:  # q / admin relaunch return None; only restart() returns prefs
            return
        boot = False
        gotinfo._rdns.clear()  # module caches outlive the app; drop them too
        gotinfo._names.clear()
        gotinfo._names.update({0: "Idle", 4: "System"})


if __name__ == "__main__":
    main()
