"""gotsys — whole-system monitor TUI for Windows, sibling of gotinfo.py.

Sparklines for CPU, RAM, GPU, VRAM, disk read/write and network down/up,
a status line (uptime, battery, swap, CPU clock), and a top-processes table.
One graph per GPU (integrated and discrete) from gpuwin (DXGI + PDH, what Task Manager reads);
NVIDIA cards add temperature and power from one long-lived `nvidia-smi -l 1`.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import socket
import subprocess
import sys
import threading
import time
from datetime import timedelta

import psutil
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Vertical
from textual.widgets import DataTable, Footer, Sparkline, Static

import gpuwin
from gotinfo import (PALETTES, SCHEMES, GotInfo, Ledger, NetTrace, auto_elevate, fmt_bytes, fmt_rate, is_admin,
                     load_prefs, pname, rates, save_prefs, use_scheme)

REFRESH = 1.0
HISTORY = 120
GPU_FIELDS = "utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,name"


class _Pin(float):
    """Invisible sentinel: sets the Sparkline's scale without being drawn."""


def _summary(part):
    return max((x for x in part if type(x) is not _Pin), default=0.0)


def pinned(hist: list, lo: float = 0.0, hi: float | None = None) -> list:
    """Textual scales a Sparkline to the data's min..max, so 2% CPU jitter would draw full height.
    Pinning lo/hi (100 for percents; peak for rates, so idle stays flat) fixes the scale."""
    return [_Pin(lo), *hist, _Pin(hi if hi is not None else max(max(hist), 1.0))]


def parse_gpu(line: str) -> dict | None:
    """One `nvidia-smi --format=csv,noheader,nounits` line -> dict; '[N/A]' fields become None."""
    parts = [p.strip() for p in line.split(",")]
    if len(parts) != 6:
        return None

    def num(s):
        try:
            return float(s)
        except ValueError:
            return None
    util, used, total, temp, power = map(num, parts[:5])
    if util is None and used is None:
        return None
    return {"util": util, "used": used, "total": total, "temp": temp, "power": power, "name": parts[5]}


_job = None


def _kill_with_us(proc):
    """Put proc in a kill-on-close job so it dies when we do, even on a hard kill or closed tab
    (on_unmount never runs then; nvidia-smi -l ignores the broken pipe and lives forever)."""
    global _job
    k32 = ctypes.windll.kernel32
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.OpenProcess.restype = wt.HANDLE
    if _job is None:
        _job = k32.CreateJobObjectW(None, None)
        info = (ctypes.c_byte * 144)()  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION (x64)
        ctypes.c_uint32.from_buffer(info, 16).value = 0x2000  # LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(_job, 9, info, ctypes.sizeof(info))  # 9 = ExtendedLimitInformation
    h = k32.OpenProcess(0x0101, False, proc.pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
    if h:
        k32.AssignProcessToJobObject(wt.HANDLE(_job), wt.HANDLE(h))
        k32.CloseHandle(wt.HANDLE(h))


class GpuReader:
    """Reads `nvidia-smi -l 1` on a daemon thread; .latest is the newest sample or None.
    Only for temp/power (and util if PDH is unavailable). ponytail: first NVIDIA card only."""

    def __init__(self):
        self.latest: dict | None = None
        self.error = ""
        self.proc = None
        try:
            self.proc = subprocess.Popen(
                ["nvidia-smi", f"--query-gpu={GPU_FIELDS}", "--format=csv,noheader,nounits", "-l", "1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            self.error = "nvidia-smi not found"
            return
        _kill_with_us(self.proc)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        cur = None
        for line in self.proc.stdout:
            g = parse_gpu(line)
            if g and (cur is None or g["name"] == cur):  # multi-GPU: follow the first card only
                cur = g["name"]
                self.latest = g
        self.latest = None  # never show a dead reader's last sample as live
        self.error = self.error or "nvidia-smi exited"

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


class _SPI(ctypes.Structure):
    """SYSTEM_PROCESS_INFORMATION (x64). One NtQuerySystemInformation call returns every process with
    CPU times, memory and I/O, no OpenProcess and no admin. psutil per-process calls on Windows took
    ~5 s per tick for ~450 processes (AccessDenied fallbacks re-enumerate the whole system each call)."""
    _fields_ = [("NextEntryOffset", wt.ULONG), ("NumberOfThreads", wt.ULONG),
                ("WorkingSetPrivateSize", ctypes.c_longlong), ("HardFaultCount", wt.ULONG),
                ("NumberOfThreadsHighWatermark", wt.ULONG), ("CycleTime", ctypes.c_ulonglong),
                ("CreateTime", ctypes.c_longlong), ("UserTime", ctypes.c_longlong), ("KernelTime", ctypes.c_longlong),
                ("NameLength", wt.USHORT), ("NameMax", wt.USHORT), ("NameBuffer", ctypes.c_void_p),
                ("BasePriority", wt.LONG), ("UniqueProcessId", ctypes.c_void_p),
                ("InheritedFromUniqueProcessId", ctypes.c_void_p), ("HandleCount", wt.ULONG),
                ("SessionId", wt.ULONG), ("UniqueProcessKey", ctypes.c_void_p),
                ("PeakVirtualSize", ctypes.c_size_t), ("VirtualSize", ctypes.c_size_t),
                ("PageFaultCount", wt.ULONG), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t), ("PrivatePageCount", ctypes.c_size_t),
                ("ReadOperationCount", ctypes.c_ulonglong), ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong), ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong), ("OtherTransferCount", ctypes.c_ulonglong)]


assert _SPI.UniqueProcessId.offset == 80 and _SPI.WorkingSetSize.offset == 144 and _SPI.ReadTransferCount.offset == 232


def proc_snapshot() -> dict:
    """{pid: (name, cpu_100ns, private_ws, read_bytes, write_bytes, threads, handles)}."""
    ntq = ctypes.windll.ntdll.NtQuerySystemInformation
    size = 1 << 20
    while True:
        buf = ctypes.create_string_buffer(size)
        ret = wt.ULONG()
        st = ntq(5, buf, size, ctypes.byref(ret)) & 0xFFFFFFFF  # 5 = SystemProcessInformation
        if st != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH: grow and retry
            break
        size = max(size * 2, ret.value + 65536)
    if st:
        raise OSError(f"NtQuerySystemInformation 0x{st:08X}")
    out, off, base = {}, 0, ctypes.addressof(buf)
    while True:
        p = _SPI.from_address(base + off)
        pid = p.UniqueProcessId or 0
        name = ctypes.wstring_at(p.NameBuffer, p.NameLength // 2) if p.NameBuffer else ("Idle" if pid == 0 else "?")
        out[pid] = (name, p.UserTime + p.KernelTime, p.WorkingSetPrivateSize, p.ReadTransferCount,
                    p.WriteTransferCount, p.NumberOfThreads, p.HandleCount)
        if not p.NextEntryOffset:
            return out
        off += p.NextEntryOffset


def gpu_stats(a: dict, pdh: tuple | None, smi: dict | None) -> dict:
    """Merge one DXGI adapter with its PDH sample (util, dedicated, shared) and nvidia-smi sample.
    iGPUs live in shared system memory; discrete cards in dedicated VRAM."""
    util, ded, shr = pdh or (None, None, None)
    if util is None and smi:
        util = smi["util"]
    if a["integrated"]:
        mem, total = shr, a["shared"]
    else:
        mem, total = ded, a["dedicated"]
        if mem is None and smi and smi["used"] is not None:
            mem = smi["used"] * 2**20
    return {"util": util, "mem": mem or 0, "mem_total": total,
            "mem_pct": 100 * mem / total if mem is not None and total else None,
            "temp": smi and smi["temp"], "power": smi and smi["power"]}


def gpu_label(a: dict, st: dict) -> str:
    """'NVIDIA 37%  2.1/16.0 G 55°C 9 W' — value first so a narrow cell clips only the dim tail."""
    tail = f"{st['mem'] / 2**30:.1f}/{st['mem_total'] / 2**30:.1f} G"
    if st["temp"] is not None:
        tail += f" {st['temp']:.0f}°C"
    if st["power"] is not None:
        tail += f" {st['power']:.0f} W"
    kind = "iGPU" if a["integrated"] else a["vendor"]
    return f"[b]{kind}[/] {fmt_pct(st['util'])}  [dim]{tail}[/]"


def fmt_pct(v) -> str:
    return "—" if v is None else f"{v:.0f}%"


def fmt_up(seconds: float) -> str:
    d = timedelta(seconds=int(seconds))
    return f"{d.days}d {d.seconds // 3600:02}:{d.seconds // 60 % 60:02}" if d.days else str(d)


CSS = """
#status { height: 1; padding: 0 1; background: $panel; }
#graphs { grid-size: 4 2; grid-columns: 1fr; height: 10; padding: 0 1; grid-gutter: 0 2; }
.cell { height: 5; }
.cell Static { height: 1; }
.cell Sparkline { height: 4; }
#sp-cpu > .sparkline--max-color { color: $accent; }
#sp-ram > .sparkline--max-color { color: $secondary; }
.gpu > .sparkline--max-color { color: $success; }
#sp-vram > .sparkline--max-color { color: $success; }
#sp-dr > .sparkline--max-color { color: $primary; }
#sp-dw > .sparkline--max-color { color: $error; }
#sp-nd > .sparkline--max-color { color: $success; }
#sp-nu > .sparkline--max-color { color: $warning; }
#cores { height: auto; padding: 0 1; }
DataTable { height: 1fr; }
/* v cycles to "none": graphs take the whole screen */
.graphs-only #graphs { height: 1fr; }
.graphs-only .cell { height: 1fr; }
.graphs-only .cell Sparkline { height: 1fr; }
"""

SORTS = {"procs": ["CPU", "Mem", "I/O"], "net": ["↓/s", "↑/s", "↓ total", "↑ total"]}
VIEWS = ["procs", "net", "none"]


class GotSys(App):
    TITLE = "gotsys"
    CSS = CSS
    BINDINGS = [
        Binding("s", "sort", "Sort"),
        Binding("v", "view", "Processes/Network/Graphs"),
        Binding("k", "cores", "Per-core"),
        Binding("t", "scheme", "Theme"),
        Binding("A", "always_admin", "Always admin"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self):
        super().__init__()
        self.gpus = gpuwin.adapters()
        try:
            self.pdh = gpuwin.PdhGpu()
        except OSError:  # GPU counters missing (old build, some RDP/VM sessions): NVIDIA still works via nvidia-smi
            self.pdh = None
        self.gpu_now: dict = {}
        # One graph per GPU; a lone GPU also gets a VRAM graph so the grid stays 4 x 2.
        self.graphs = (["cpu", "ram"] + [f"g{i}" for i in range(len(self.gpus))]
                       + (["vram"] if len(self.gpus) == 1 else []) + ["dr", "dw", "nd", "nu"])
        self.hist = {k: [0.0] * HISTORY for k in self.graphs}
        self.sort = 0
        self.view = "procs"
        # Per-process network bytes come from ETW, admin only; otherwise the Network view shows connection counts.
        self.ledger = Ledger()
        self.trace = NetTrace(self.ledger)
        # ponytail: started on first switch to Network, not at launch, so gotsys alone never takes over
        # the ETW session a running gotinfo owns (same session name). Both in Network view: last one wins.
        self.traced = None
        self.net_tot: dict = {}
        self.prefs = load_prefs("gotsys")
        self.show_cores = self.prefs.get("cores", False)
        self.scheme = self.prefs.get("scheme") if self.prefs.get("scheme") in PALETTES else "default"
        self.ncpu = psutil.cpu_count() or 1
        self.prev_t = time.monotonic()
        self.disk_prev = psutil.disk_io_counters()
        self.net_prev = psutil.net_io_counters()
        self.proc_prev: dict = {}
        self.ticks = 0
        self.sw = psutil.swap_memory()
        psutil.cpu_percent(percpu=True)  # prime: the first call always returns 0
        self.gpu = GpuReader() if any(a["vendor"] == "NVIDIA" for a in self.gpus) else None

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Grid(id="graphs"):
            for key in self.graphs:
                with Vertical(classes="cell"):
                    yield Static(id=f"lb-{key}")
                    yield Sparkline([], id=f"sp-{key}", summary_function=_summary, classes="gpu" if key[0] == "g" else "")
        yield Static(id="cores")
        yield DataTable(id="tprocs", cursor_type="row", zebra_stripes=True)
        yield DataTable(id="tnet", cursor_type="row", zebra_stripes=True)
        yield Footer()

    def on_mount(self):
        use_scheme(self, self.scheme)
        self.query_one("#tprocs", DataTable).add_columns("PID", "Process", "CPU", "Mem", "I/O read/s", "I/O write/s", "Threads", "Handles")
        self.query_one("#tnet", DataTable).add_columns("PID", "Process", "↓/s", "↑/s", "↓ total", "↑ total", "Conns")
        self.query_one("#tnet").display = False
        self.query_one("#cores").display = self.show_cores
        self.query_one("#graphs").styles.grid_size_columns = (len(self.graphs) + 1) // 2
        self.tick()
        self.set_interval(REFRESH, self.tick)

    def on_unmount(self):
        if self.traced:
            self.trace.stop()
        if self.gpu:
            self.gpu.stop()
        if self.pdh:
            self.pdh.close()

    def push(self, key: str, v: float):
        self.hist[key] = self.hist[key][1:] + [v]

    def tick(self):
        now = time.monotonic()
        dt = max(now - self.prev_t, 1e-3)
        self.prev_t = now

        cores = psutil.cpu_percent(percpu=True)
        cpu = sum(cores) / len(cores)
        vm = psutil.virtual_memory()
        self.ticks += 1
        if self.ticks % 5 == 0:  # swap_memory costs ~150 ms (PDH query); it moves slowly
            self.sw = psutil.swap_memory()
        sw = self.sw
        snap = proc_snapshot()
        disk, net = psutil.disk_io_counters(), psutil.net_io_counters()
        dr = (disk.read_bytes - self.disk_prev.read_bytes) / dt
        dw = (disk.write_bytes - self.disk_prev.write_bytes) / dt
        nd = (net.bytes_recv - self.net_prev.bytes_recv) / dt
        nu = (net.bytes_sent - self.net_prev.bytes_sent) / dt
        self.disk_prev, self.net_prev = disk, net
        freq = psutil.cpu_freq()
        lbl = {
            "cpu": f"[b]CPU[/] {cpu:.0f}%  [dim]{f'{freq.current / 1000:.2f} GHz' if freq else ''}[/]",
            "ram": f"[b]RAM[/] {vm.percent:.0f}%  [dim]{vm.used / 2**30:.1f}/{vm.total / 2**30:.1f} G[/]",
        }
        vals = {"cpu": cpu, "ram": vm.percent, "dr": dr, "dw": dw, "nd": nd, "nu": nu}
        pdh = self.pdh.read() if self.pdh else {}
        smi = self.gpu.latest if self.gpu else None
        for i, a in enumerate(self.gpus):
            st = gpu_stats(a, pdh.get(a["luid"]), smi if a["vendor"] == "NVIDIA" else None)
            vals[f"g{i}"], lbl[f"g{i}"] = st["util"], gpu_label(a, st)
            if len(self.gpus) == 1:
                vals["vram"] = st["mem_pct"]
                lbl["vram"] = (f"[b]{'Shared' if a['integrated'] else 'VRAM'}[/] {fmt_pct(st['mem_pct'])}  "
                               f"[dim]{st['mem'] / 2**30:.1f}/{st['mem_total'] / 2**30:.1f} G[/]")
        for k in self.graphs:
            self.push(k, vals.get(k) or 0.0)
        for k, v, name in (("dr", dr, "Disk R"), ("dw", dw, "Disk W"), ("nd", nd, "Net ↓"), ("nu", nu, "Net ↑")):
            # ~28 cols per cell in a 120-col terminal: value+unit first, the dim peak is what gets clipped
            lbl[k] = f"[b]{name}[/] {fmt_bytes(v)}/s  [dim]max {fmt_bytes(max(self.hist[k]))}[/]"
        for k in self.graphs:
            self.query_one(f"#lb-{k}", Static).update(lbl[k])
            pct = k not in ("dr", "dw", "nd", "nu")
            self.query_one(f"#sp-{k}", Sparkline).data = pinned(self.hist[k], 0, 100 if pct else None)

        bits = [socket.gethostname(), f"up {fmt_up(time.time() - psutil.boot_time())}",
                f"swap {sw.percent:.0f}% ({fmt_bytes(sw.used)})", f"{self.ncpu} CPUs", f"{len(snap) - 1} procs"]
        bat = psutil.sensors_battery()
        if bat:
            bits.append(f"battery {bat.percent:.0f}%{' ⚡' if bat.power_plugged else ''}")
        self.query_one("#status", Static).update("   ".join(bits))
        if self.show_cores:
            self.query_one("#cores", Static).update("  ".join(f"[dim]{i:>2}[/] {c:3.0f}%" for i, c in enumerate(cores)))
        self.fill_procs(snap, dt)  # always: keeps proc_prev fresh so CPU % is right when switching back
        self.fill_net(dt)

    def fill_procs(self, snap: dict, dt: float):
        rows = []
        for pid, (name, cpu_t, mem, rd, wr, threads, handles) in snap.items():
            if pid == 0:  # System Idle Process: its "CPU" is idle time
                continue
            # Key on (pid, name) so a reused PID doesn't inherit the dead process's counters.
            pc, pr, pw = self.proc_prev.get((pid, name), (cpu_t, rd, wr))
            cpu = 100 * (cpu_t - pc) / (dt * 1e7 * self.ncpu)  # 100 ns units; % of whole machine, like Task Manager
            rr, rw = (rd - pr) / dt, (wr - pw) / dt
            key = -[cpu, mem, rr + rw][self.sort % 3]
            rows.append((key, pid, [str(pid), name, f"{cpu:.1f}%" if cpu >= 0.05 else "", fmt_bytes(mem),
                                    fmt_rate(rr), fmt_rate(rw), str(threads), str(handles)]))
        self.proc_prev = {(pid, v[0]): (v[1], v[3], v[4]) for pid, v in snap.items()}
        rows.sort(key=lambda r: (r[0], r[2][1].lower()))
        GotInfo.refill(self.query_one("#tprocs", DataTable), [(str(pid), cells) for _, pid, cells in rows])

    def fill_net(self, dt: float):
        tot, _ = self.ledger.snapshot()
        rate, self.net_tot = rates(tot, self.net_tot, dt), tot
        if self.view != "net":  # net_connections is the costly part; skip it while hidden
            return
        nconn: dict = {}
        try:
            for c in psutil.net_connections("inet"):
                if c.pid:
                    nconn[c.pid] = nconn.get(c.pid, 0) + 1
        except psutil.AccessDenied:
            pass
        rows = []
        for pid in set(tot) | set(nconn):
            t, r = tot.get(pid, (0, 0)), rate.get(pid, (0, 0))
            key = -[r[0], r[1], t[0], t[1]][self.sort % 4]
            rows.append((key, pid, [str(pid), pname(pid), fmt_rate(r[0]), fmt_rate(r[1]),
                                    fmt_bytes(t[0]), fmt_bytes(t[1]), str(nconn.get(pid, ""))]))
        rows.sort(key=lambda r: (r[0], r[2][1].lower()))
        GotInfo.refill(self.query_one("#tnet", DataTable), [(str(pid), cells) for _, pid, cells in rows])

    def action_sort(self):
        if self.view == "none":
            return
        names = SORTS[self.view]
        self.sort = (self.sort % len(names) + 1) % len(names)
        self.notify(f"Sort: {names[self.sort]}", timeout=1.5)

    def action_view(self):
        self.view = VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)]
        self.sort = 0
        self.query_one("#tprocs").display = self.view == "procs"
        self.query_one("#tnet").display = self.view == "net"
        if self.view == "net" and self.traced is None:
            self.traced = is_admin() and self.trace.start()
        self.screen.set_class(self.view == "none", "graphs-only")
        note = "" if self.traced or self.view != "net" else " (connections only: run as admin for bytes)"
        self.notify(f"View: {dict(procs='Processes', net='Network', none='Graphs only')[self.view]}{note}", timeout=2)
        self.tick()

    def action_cores(self):
        self.show_cores = not self.show_cores
        self.query_one("#cores").display = self.show_cores
        self.prefs["cores"] = self.show_cores
        save_prefs("gotsys", self.prefs)

    def action_scheme(self):
        self.scheme = SCHEMES[(SCHEMES.index(self.scheme) + 1) % len(SCHEMES)]
        use_scheme(self, self.scheme)
        self.prefs["scheme"] = self.scheme
        save_prefs("gotsys", self.prefs)
        self.notify(f"Theme: {self.scheme}", timeout=1.5)

    def action_always_admin(self):
        self.prefs["always_admin"] = not self.prefs.get("always_admin", False)
        save_prefs("gotsys", self.prefs)
        self.notify(f"Start as admin: {'on' if self.prefs['always_admin'] else 'off'} (for network bytes)", timeout=2)


def _selftest():
    g = parse_gpu("37, 2048, 16303, 54, 9.55, NVIDIA GeForce RTX 5080 Laptop GPU")
    assert g == {"util": 37.0, "used": 2048.0, "total": 16303.0, "temp": 54.0, "power": 9.55,
                 "name": "NVIDIA GeForce RTX 5080 Laptop GPU"}, g
    g = parse_gpu("12, 100, 4096, [N/A], [N/A], Some GPU")
    assert g["temp"] is None and g["power"] is None and g["util"] == 12.0
    assert parse_gpu("garbage") is None and parse_gpu("[N/A], [N/A], 1, 2, 3, x") is None
    d = pinned([3.0, 4.0], 0, 100)
    assert min(d) == 0 and max(d) == 100 and _summary(d) == 4.0 and _summary([_Pin(100)]) == 0.0
    assert max(pinned([0.0, 0.0])) == 1.0  # idle rate graph stays flat, not divide-by-zero
    import os
    snap = proc_snapshot()
    me = snap[os.getpid()]
    assert me[0].lower() == os.path.basename(sys.executable).lower() and me[1] > 0 and me[2] > 0 and me[5] >= 1, me
    assert len(snap) > 20 and 4 in snap, len(snap)
    ig = {"integrated": True, "vendor": "Intel", "shared": 32 * 2**30, "dedicated": 2**27}
    dg = {"integrated": False, "vendor": "NVIDIA", "shared": 32 * 2**30, "dedicated": 16 * 2**30}
    st = gpu_stats(ig, (12.0, 0.0, 8 * 2**30), None)
    assert st["util"] == 12.0 and st["mem_pct"] == 25.0 and st["temp"] is None, st
    assert gpu_label(ig, st) == "[b]iGPU[/] 12%  [dim]8.0/32.0 G[/]", gpu_label(ig, st)
    smi = {"util": 40.0, "used": 4096.0, "total": 16384.0, "temp": 60.0, "power": 30.0, "name": "x"}
    st = gpu_stats(dg, None, smi)  # no PDH: falls back to nvidia-smi
    assert st["util"] == 40.0 and st["mem_pct"] == 25.0 and st["temp"] == 60.0, st
    assert gpu_label(dg, st) == "[b]NVIDIA[/] 40%  [dim]4.0/16.0 G 60°C 30 W[/]"
    assert gpu_stats(dg, (5.0, 2**30, 0.0), smi)["util"] == 5.0  # PDH wins when present
    assert fmt_up(90061) == "1d 01:01" and fmt_up(61) == "0:01:01" and fmt_pct(None) == "—"
    print("gotsys selftest ok")


def main():
    if "--selftest" in sys.argv:
        _selftest()
        return
    if auto_elevate("gotsys"):
        return
    GotSys().run()


if __name__ == "__main__":
    main()
