# gotinfo.local

[![VARØ Industries](https://img.shields.io/badge/VAR%C3%98-Industries-c8883e?style=flat-square)](https://varo.industries)

> **What's using my network?** A console network monitor for Windows, a sibling of [HTopWin](https://github.com/VAROIndustries/HTopWin). It's the local companion to [gotinfo.net](https://gotinfo.net).

Built with [Textual](https://textual.textualize.io/) + [psutil](https://psutil.readthedocs.io/). Per-process bytes come from ETW (`Microsoft-Windows-Kernel-Network`) through plain ctypes, with no other dependencies.

## Features
- **NIC down/up**: live rate, total and peak since launch, with 2-minute sparklines
- **Processes tab**: download and upload rate per process, totals since launch, and open connection count
- **Details** (Enter): exe, command line, user, start time, memory, and every remote endpoint with reverse DNS, state and rx/tx
- **Ports tab**: every open TCP/UDP port (listening, bound and connected) with its owning process, rx/tx rate and totals
- Covers TCP **and UDP** (so QUIC/HTTP3 traffic shows up), IPv4 + IPv6, and connections too short-lived to appear in a poll

## Install
Download `gotinfo.local-Setup-vX.Y.Z.exe` from [Releases](https://github.com/VAROIndustries/gotinfo.local/releases) and run it. It installs per-user, so no admin is needed for the install itself. It adds a Start menu entry and puts `gotinfo` on your PATH. Open a new terminal and run `gotinfo`, then press `a` for an elevated view.

To build the installer yourself, you need PyInstaller and [Inno Setup 6](https://jrsoftware.org/isinfo.php):
```
python build.py
```

## Run from source
```
pip install -r requirements.txt
python gotinfo.py
```
**Per-process bytes need an elevated (admin) console.** Without admin you still get the NIC totals and the full port and connection list, and pressing `a` relaunches it elevated.

| Key | Action |
|---|---|
| `1` / `2` | Processes / Ports |
| `Enter` | Details for the selected process |
| `s` | Cycle sort: ↓/s, ↑/s, ↓ total, ↑ total |
| `c` | Hide/show closed ports |
| `t` | Cycle theme: the default look, then every gothack theme (see below) |
| `a` | Relaunch as admin |
| `A` (Shift+A) | Always start as admin (toggle, remembered) |
| `r` | Reset totals |
| `q` | Quit |

Settings you change (sort, hidden closed ports, themes, panels, always-admin) are saved per app in `%LOCALAPPDATA%\gotinfo.local\<app>.json` and restored on the next launch. With always-admin on, the app asks UAC at launch and reopens elevated in Windows Terminal. Declining UAC runs it without admin.

## gotsys: whole-system monitor
`gotsys` (or `python gotsys.py`) shows 2-minute sparklines for CPU, RAM, each GPU, disk read/write and network down/up. It also shows a status line (uptime, swap, process count, battery) and a process table with CPU, private memory, I/O rate, threads and handles. No admin is needed: process stats come from one `NtQuerySystemInformation` call.

Every GPU gets its own graph, integrated (Intel/AMD) and discrete. `gpuwin.py` finds adapters through DXGI and reads the same GPU Engine and GPU Adapter Memory counters as Task Manager. NVIDIA cards also show temperature and power from `nvidia-smi`. A machine with one GPU also gets a VRAM graph.

| Key | Action |
|---|---|
| `v` | Cycle bottom panel: Processes, Network (per-process bytes need admin), none (graphs fill the screen) |
| `s` | Cycle sort: CPU, Mem, I/O (Network: ↓/s, ↑/s, ↓ total, ↑ total) |
| `k` | Show/hide per-core CPU |
| `t` | Cycle theme: the default look, then every gothack theme (see below) |
| `A` (Shift+A) | Always start as admin (for per-process network bytes) |
| `q` | Quit |

Process I/O counts all I/O (disk, network, devices), as Windows reports it. Test with `python gotsys.py --selftest` and `python test_gotsys.py`.

## gothack: hacker-movie mode
`gothack` (or `python gothack.py`) shows the same live data as `gotinfo`, styled as the monitor from a hacker movie. It opens with a boot sequence built from real facts about your machine (interfaces, privilege level, ETW hook, socket count), then shows a phosphor-green NETSEC TERMINAL:
- **Intercept log**: real connections and listeners as they open (`+`) and close (`×`), with reverse DNS
- **Target lock**: the process using the most bandwidth right now, with its rates, links and remote hosts
- **Data rain**: a column of falling hex that speeds up and slows down with your actual throughput
- **System vitals**: the same CPU, RAM, per-GPU (iGPU and discrete, with NVIDIA temperature and power), disk read/write and network graphs as `gotsys`, across the top
- Process details open as a **subject dossier**
- **Expanse skins** (`mcrn`, `unn`, `belter`, `proto`): these four themes also turn the terminal into a ship console. Panels get thin round borders and ship wording (Ship status, Tactical, Comms // Tightbeam, Contact profile), the boot sequence becomes a reactor start-up, and the data rain slows to a star drift. The colours are an interpretation, set in `PALETTES` in `gotinfo.py`.

| Key / flag | Action |
|---|---|
| `t` or click **Theme** | Cycle theme: phosphor green, amber, ice, cyberpunk, 2077, mcrn, unn, belter, proto |
| `v` | Hide/show the system vitals graphs |
| any key | Skip the boot sequence |
| `--no-boot` | Start without the boot sequence |
| `--theme amber` | Start in a given theme (`phosphor`, `amber`, `ice`, `cyberpunk`, `2077`, `mcrn`, `unn`, `belter`, `proto`) |

All of the `gotinfo` keys (`1`, `2`, `s`, `c`, `Enter`, `a`, `A`, `r`, `q`) work the same way. Test with `python gothack.py --selftest` and `python test_gothack.py`.

## gotclaude: Claude plan status
`gotclaude` (or `python gotclaude.py`) shows your Claude plan status in the gothack terminal style. It reads Claude Code's login (`~/.claude/.credentials.json`) and polls the usage endpoint every 60 seconds:
- **Plan limits**: 5-hour session, weekly all models, weekly Fable, and any new scoped limit (for example Duet) as soon as the endpoint reports it, each with its reset countdown
- **Usage credits**: spent / monthly cap
- **API**: month-to-date API spend, when `ANTHROPIC_ADMIN_KEY` holds an Anthropic Admin API key
- **1W split**: share of the weekly window per surface (Claude Code, Chats, Cowork, and new ones as they appear)
- **Waiting on you**: running Claude Code sessions that are idle, longest wait first. Click a row or press `Enter` to bring its terminal window to the front. A session with no local window (Claude Desktop, remote) opens on claude.ai/code instead.

Keys: `w` open the selected session on claude.ai/code, `t` theme, `r` refresh now, `q` quit. `--theme amber` starts in a given theme; otherwise the last theme you picked. Test with `python gotclaude.py --selftest` and `python test_gotclaude.py`.

## gotagents: multi-agent / LLM status
`gotagents` (or `python gotagents.py`) shows all detected AI coding agents on one screen in the gothack terminal style, while keeping `gotclaude` available standalone:
- **Claude**: plan limits, usage credits, 1W surface split, optional Anthropic Admin API spend (`ANTHROPIC_ADMIN_KEY`), and waiting Claude Code sessions
- **Google // AGY**: Antigravity quotas via `agy usage --json` (Gemini + third-party model pools, 5-hour and weekly limits) and active/recent conversations via `agy conversations list`
- **OpenAI // Codex**: ChatGPT/Codex plan windows (`~/.codex/auth.json` via `codex login`), optional OpenAI Admin API spend (`OPENAI_ADMIN_KEY`), and live Codex sessions
- **Unified sessions table**: every detected agent's waiting/active sessions in one table. Click a row or press `Enter` to raise its terminal, open on the web, or resume an `agy` conversation.

Only providers installed or configured on your machine are shown by default; press `p` to toggle all supported providers (with setup hints for any not yet configured). Keys: `t` theme, `r` refresh now, `w` open on web, `a` show/hide API spend lines, `p` all/detected providers, `q` quit. Test with `python gotagents.py --selftest` and `python test_gotagents.py`.

## Test
```
python gotinfo.py --selftest
python test_smoke.py
```
`python netetw.py` (elevated) runs a 10-second live capture and prints the top talkers.

## Notes
- Totals count from launch. ETW only sees traffic while the session is running.
- The trace session is named `GotInfoLocalNet`. A stale one left by a crash is stopped automatically on the next start.
- x64 Python only, because the ETW struct layout is asserted at import.
