"""r7sctl logs and r7sctl system-check."""

from __future__ import annotations

import json
import os
import resource
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import click

from .client import Client, DaemonUnavailable
from .eventlog import PRIORITY_NAMES, JournalSink, Record, default_event_file, parse_priority
from .eventlog_read import Filters, LogReadError, follow_file, parse_time, read_file, read_journal, tail
from .store import default_state_dir


def _err(msg: str) -> None:
    click.echo(f"r7sctl: {msg}", err=True)


# --- logs -----------------------------------------------------------------------

PRIO_STYLE = {0: "red", 1: "red", 2: "red", 3: "red", 4: "yellow", 5: "cyan", 6: None, 7: "bright_black"}


def _format(r: Record, color: bool) -> str:
    ts = time.strftime("%b %d %H:%M:%S", time.localtime(r.time))
    prio = PRIORITY_NAMES.get(r.priority, str(r.priority))
    line = f"{ts}  {prio:<7}  {r.object:<28}  {r.reason}: {r.message}"
    style = PRIO_STYLE.get(r.priority)
    return click.style(line, fg=style) if color and style else line


def _detect_backend(socket: str | None, backend: str, file: str | None) -> tuple[str, Path | None]:
    if file:
        return "file", Path(file)
    if backend in ("journal", "file"):
        return backend, default_event_file(default_state_dir()) if backend == "file" else None
    try:
        code, st = Client(socket, timeout=2).get("/v1/status")
        logcfg = (st.get("daemon") or {}).get("log") or {}
        if code == 200 and logcfg.get("backend") == "file" and logcfg.get("file"):
            return "file", Path(logcfg["file"])
        if code == 200 and logcfg.get("backend") == "journal":
            return "journal", None
    except (DaemonUnavailable, OSError, ValueError):
        pass
    if shutil.which("journalctl") and JournalSink.available():
        return "journal", None
    return "file", default_event_file(default_state_dir())


def _register_logs(main: click.Group) -> None:
    @main.command()
    @click.option("-f", "--follow", is_flag=True, help="Keep printing new events.")
    @click.option("--since", help="e.g. '5 minutes ago', 'today', '14:30', '2026-11-15 14:30'.")
    @click.option("--until", "until_", help="Same formats as --since.")
    @click.option("-u", "--unit", help="plugin, plugin/amp, connection, device/scarlett, rig/NAME, r7sd, jack …")
    @click.option("-p", "--priority", help="Show this priority and more severe: err, warning, notice, info, debug.")
    @click.option("-t", "--type", "type_",
                  type=click.Choice(["xrun", "plugin", "connection", "device", "midi", "host", "reconciler", "system"]))
    @click.option("--rig", help="Only events recorded while this rig was active.")
    @click.option("-n", "--lines", type=int, help="Show the last N events (default 50 without --since).")
    @click.option("-o", "--output", type=click.Choice(["text", "json"]), default="text", show_default=True)
    @click.option("--backend", type=click.Choice(["auto", "journal", "file"]), default="auto", show_default=True)
    @click.option("--file", "file_", metavar="PATH", help="Read this events.jsonl instead.")
    @click.option("--socket", envvar="R7S_SOCKET", metavar="PATH")
    def logs(follow, since, until_, unit, priority, type_, rig, lines, output, backend, file_, socket):
        """Show r7sd's structured event log (journal or JSON file)."""
        try:
            f = Filters(
                since=parse_time(since) if since else None,
                until=parse_time(until_) if until_ else None,
                priority=parse_priority(priority) if priority else None,
                unit=unit, type=type_, rig=rig,
            )
        except ValueError as e:
            _err(str(e))
            sys.exit(2)
        if lines is None and since is None:
            lines = 50
        kind, path = _detect_backend(socket, backend, file_)
        color = output == "text" and sys.stdout.isatty()

        def show(r: Record) -> None:
            if output == "json":
                click.echo(r.to_json_line())
            else:
                click.echo(_format(r, color))
            sys.stdout.flush()

        try:
            if kind == "journal":
                # journalctl applies -n before our Python-side filters, so
                # over-fetch when filters it can't express are in play.
                fetch = None if (lines and (unit and "/" not in unit)) else lines
                recs = [] if lines == 0 else list(read_journal(f, since, until_, fetch, follow=False))
                for r in tail(recs, lines):
                    show(r)
                if follow:
                    for r in read_journal(f, None, None, 0, follow=True):
                        show(r)
            else:
                assert path is not None
                if not path.exists() and not follow:
                    _err(f"no event log at {path} (is r7sd using the journal? try --backend journal)")
                    sys.exit(1)
                for r in read_file(path, f, lines):
                    show(r)
                if follow:
                    for r in follow_file(path, f):
                        show(r)
        except LogReadError as e:
            _err(str(e))
            sys.exit(1)
        except KeyboardInterrupt:
            pass


# --- system-check -------------------------------------------------------------------


@dataclass
class Check:
    name: str
    status: str  # ok | warn | fail | info
    detail: str
    hint: str | None = None


def _run(args: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def check_pipewire() -> list[Check]:
    out = []
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    sock = os.path.join(runtime, "pipewire-0") if runtime else ""
    if not sock or not os.path.exists(sock):
        out.append(Check("PipeWire", "fail", "no PipeWire socket in $XDG_RUNTIME_DIR",
                         "systemctl --user start pipewire wireplumber (or use jackd: device edges won't resolve)"))
    else:
        rc, txt = _run(["pipewire", "--version"]) if shutil.which("pipewire") else (1, "")
        ver = next((ln.split()[-1] for ln in txt.splitlines() if "libpipewire" in ln.lower()), "")
        out.append(Check("PipeWire", "ok", f"running{f' (libpipewire {ver})' if ver else ''}"))
    if shutil.which("pw-jack"):
        out.append(Check("pipewire-jack", "ok", "pw-jack available"))
    else:
        out.append(Check("pipewire-jack", "warn", "pw-jack not found; r7sd will use the system libjack",
                         "sudo apt install pipewire-jack"))
    if shutil.which("pw-dump"):
        rc, _ = _run(["pw-dump"], 5)
        out.append(Check("pw-dump", "ok" if rc == 0 else "fail", "hardware inventory works" if rc == 0
                         else "pw-dump failed", None if rc == 0 else "is PipeWire running for this user?"))
    else:
        out.append(Check("pw-dump", "fail", "not found; Devices can't be resolved", "install pipewire-bin"))
    return out


def check_jack() -> Check:
    code = ("import jack; c = jack.Client('r7s-system-check', no_start_server=True); "
            "print(c.samplerate, c.blocksize, round(c.cpu_load(), 1)); c.close()")
    args = [sys.executable, "-c", code]
    if shutil.which("pw-jack") and "pipewire-0.3/jack" not in os.environ.get("LD_LIBRARY_PATH", ""):
        args = [shutil.which("pw-jack"), *args]
    rc, txt = _run(args, 10)
    last = txt.splitlines()[-1] if txt else ""
    parts = last.split()
    if rc == 0 and len(parts) == 3:
        rate, block, load = parts
        latency = int(block) / int(rate) * 1000
        return Check("JACK", "ok", f"{rate} Hz, {block} frames ({latency:.1f} ms), DSP load {load}%")
    return Check("JACK", "fail", f"can't connect a JACK client: {last or rc}",
                 "start PipeWire (with pipewire-jack) or jackd")


def check_jalv(configured: str | None) -> Check:
    from .backend.jalv import FIXED_VERSION, find_jalv, is_patched, jalv_version  # noqa: PLC0415

    exe = find_jalv(configured)
    if exe is None:
        return Check("jalv", "fail", "not found", "build the patched jalv: third_party/jalv/build.sh")
    v = jalv_version(exe)
    vs = ".".join(map(str, v)) if v else "unknown version"
    if is_patched(exe):
        return Check("jalv", "ok", f"{vs} (patched) at {exe}")
    if v and v >= FIXED_VERSION:
        return Check("jalv", "ok", f"{vs} at {exe}")
    return Check("jalv", "fail", f"{vs} at {exe}: ignores live parameter changes",
                 "build the patched jalv: third_party/jalv/build.sh")


def check_carla(socket: str | None) -> list[Check]:
    """Carla is optional: a problem only if the daemon has a Carla host."""
    from .backend.carla import BINDINGS, INSTALL_HINT, LIBRARY  # noqa: PLC0415

    uses = False
    try:
        code, st = Client(socket, timeout=2).get("/v1/status")
        uses = code == 200 and any(h.get("driver") == "carla" for h in (st.get("hosts") or {}).values())
    except (DaemonUnavailable, OSError, ValueError):
        pass
    missing = [str(f) for f in (LIBRARY, BINDINGS) if not f.is_file()]
    if missing:
        if uses:
            return [Check("carla", "fail", f"a PluginHost uses driver: carla, but {', '.join(missing)} is missing",
                          INSTALL_HINT)]
        return [Check("carla", "info", "not installed (only needed for a driver: carla PluginHost)", INSTALL_HINT)]
    out = [Check("carla", "ok", f"engine library at {LIBRARY}" + (" (in use)" if uses else ""))]
    rc, _ = _run(["/usr/bin/python3", "-c", "import PyQt5.QtWidgets"], 10)
    if rc == 0:
        out.append(Check("system Qt", "ok", "python3-pyqt5 (for the plugin window tray)"))
    else:
        out.append(Check("system Qt", "warn", "python3-pyqt5 not importable by /usr/bin/python3",
                         "sudo apt install python3-pyqt5 (needed for the tray)"))
    out.extend(check_wine(LIBRARY.parent))
    return out


WINE_HINT = "sudo apt install wine wine64 wine32:i386"
JACKBRIDGE_HINT = ("sudo apt install carla-bridge-wine64; on Ubuntu 26.04 it collides with carla-lv2's links, so: "
                   "sudo dpkg -i --force-overwrite /var/cache/apt/archives/carla-bridge-wine64_*.deb")


def _windows_plugins() -> dict[str, int]:
    """How many Windows plugins of each platform the Wine prefix holds."""
    from . import vst3  # noqa: PLC0415

    found = [*vst3._bundles(Path(os.path.expanduser(vst3.wine_vst3_dir())))]
    for d in vst3.wine_vst2_dirs():
        found.extend(vst3._bundles(Path(os.path.expanduser(d)), "vst2"))
    counts: dict[str, int] = {}
    for q in found:
        kind = vst3.platform_of(q)
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _bridge_gap(lib_dir: Path, bits: str) -> tuple[str, str] | None:
    """What's missing of Carla's Wine bridge for 64- or 32-bit Windows plugins, and the fix; None if nothing."""
    bridge, jackbridge = lib_dir / f"carla-bridge-win{bits}.exe", lib_dir / f"jackbridge-wine{bits}.dll"
    if not bridge.exists():
        return f"{bridge} is missing", f"sudo apt install carla-bridge-win{bits}"
    if not jackbridge.exists():
        return (f"{jackbridge} is missing: {bits}-bit Windows plugins can't reach JACK",
                JACKBRIDGE_HINT if bits == "64" else "sudo apt install carla-bridge-wine32")
    return None


def check_wine(lib_dir: Path) -> list[Check]:
    """Windows plugins: Wine, Carla's Windows bridges (64- and 32-bit), and
    the libraries that connect them to JACK (only needed if you use Windows
    plugins). A missing part is a warning when the Wine prefix holds plugins
    that need it."""
    from . import vst3  # noqa: PLC0415
    from .backend.carla_host import WINE32_LOADER  # noqa: PLC0415

    if vst3.machine_cpu() != "x86_64":
        return []  # the Windows lines under the plugin formats say why
    counts = _windows_plugins()
    n64, n32 = counts.get("win64", 0), counts.get("win32", 0)
    sev = "warn" if n64 + n32 else "info"
    why = (f" ({n64 + n32} Windows plugin(s) in the Wine prefix: {n64} 64-bit, {n32} 32-bit)" if n64 + n32
           else " (only needed for Windows plugins)")
    wine = shutil.which(os.environ.get("R7S_WINE", "wine"))
    if wine is None:
        return [Check("wine", sev, "not installed" + why, WINE_HINT)]
    rc, out = _run([wine, "--version"], 20)
    out_ = [Check("wine", "ok", (out.strip() if rc == 0 else wine) + why.replace(" (only needed", " (for"))]
    for bits, n in (("64", n64), ("32", n32)):
        name = "carla wine bridge" if bits == "64" else "carla 32-bit wine bridge"
        gap = _bridge_gap(lib_dir, bits)
        if gap:
            out_.append(Check(name, "warn" if n else "info", *gap))
        else:
            out_.append(Check(name, "ok", f"carla-bridge-win{bits}.exe and jackbridge-wine{bits}.dll"))
    if not os.access(WINE32_LOADER, os.X_OK):
        out_.append(Check("wine 32-bit loader", "warn" if n32 else "info",
                          f"{WINE32_LOADER} is missing: 32-bit Windows plugins may not reach JACK",
                          "sudo apt install wine32:i386"))
    return out_


@dataclass
class FormatFacts:
    """What decides which plugin formats this machine can run (system-check's plugin format lines)."""
    cpu: str  # as VST3 names it: x86_64, aarch64, armv7l
    jalv: Check  # the jalv component check: usable when ok
    carla: bool  # Carla's engine library and Python bindings are installed
    lv2: int
    lv2_where: str  # "in 2 of 4 paths (defaults)"
    vst3: dict[str, int]  # Linux VST3s: "here" (a build for this CPU), "other" (none for it)
    vst2: dict[str, int]  # Linux VST2s: "here", "other" (another CPU, or 32-bit)
    wine: bool
    bridges: dict[str, tuple[str, str] | None]  # "64"/"32": what's missing and the fix, or None
    wine32_loader: bool
    windows: dict[str, int]  # Windows plugins in the Wine prefix: "win64", "win32"


def _linux_counts(fmt: str, cpu: str) -> dict[str, int]:
    from . import vst3  # noqa: PLC0415

    out = {"here": 0, "other": 0}
    for q in vst3.installed(fmt=fmt):
        if vst3.platform_of(q) in ("win64", "win32"):
            continue
        out["here" if cpu in vst3.linux_cpus(q) else "other"] += 1
    return out


def gather_format_facts(jalv: Check) -> FormatFacts:
    from . import vst3  # noqa: PLC0415
    from .backend.carla import BINDINGS, LIBRARY  # noqa: PLC0415
    from .backend.carla_host import WINE32_LOADER  # noqa: PLC0415
    from .config import resolve_plugin_paths  # noqa: PLC0415
    from .lv2.world import PluginWorld  # noqa: PLC0415

    cpu = vst3.machine_cpu()
    paths = resolve_plugin_paths(())
    existing = [p for p in paths.paths if Path(os.path.expanduser(p)).is_dir()]
    return FormatFacts(
        cpu=cpu, jalv=jalv, carla=LIBRARY.is_file() and BINDINGS.is_file(),
        lv2=len(PluginWorld.load(paths.paths).plugins),
        lv2_where=f"in {len(existing)} of {len(paths.paths)} paths ({paths.origin})",
        vst3=_linux_counts("vst3", cpu), vst2=_linux_counts("vst2", cpu),
        wine=shutil.which(os.environ.get("R7S_WINE", "wine")) is not None,
        bridges={b: _bridge_gap(LIBRARY.parent, b) for b in ("64", "32")},
        wine32_loader=os.access(WINE32_LOADER, os.X_OK),
        windows=_windows_plugins() if cpu == "x86_64" else {})


def _cant(name: str, n: int, why: str, hint: str | None) -> Check:
    """A format this machine can't run: a warning if plugins of it are installed (they won't load)."""
    return Check(name, "warn" if n else "info", why + (f"; {n} installed won't load" if n else ""), hint)


def format_checks(f: FormatFacts) -> list[Check]:
    """One line per kind of plugin: can this machine run it, and if not, what's missing."""
    from .backend.carla import INSTALL_HINT  # noqa: PLC0415

    out: list[Check] = []
    hosts = [h for h, ok in (("jalv", f.jalv.status == "ok"), ("Carla", f.carla)) if ok]
    if not hosts:
        out.append(_cant("LV2", f.lv2, f"no host: jalv {f.jalv.detail}, and Carla isn't installed", f.jalv.hint))
    elif f.lv2 == 0:
        out.append(Check("LV2", "warn", f"runs on {' and '.join(hosts)}, but no LV2 plugins {f.lv2_where}",
                         "install LV2 plugins (e.g. apt install lsp-plugins-lv2 zam-plugins)"))
    else:
        out.append(Check("LV2", "ok", f"{f.lv2} installed {f.lv2_where}; runs on {' and '.join(hosts)}"))

    for name, c in (("VST3", f.vst3), ("VST2", f.vst2)):
        other = (f"; {c['other']} more are built only for another CPU" + (" or 32-bit" if name == "VST2" else "")
                 + f" (not {f.cpu}) and won't load") if c["other"] else ""
        if not f.carla:
            out.append(_cant(name, c["here"], "needs Carla, which isn't installed", INSTALL_HINT))
        elif c["other"]:
            out.append(Check(name, "warn", f"{c['here']} installed run on Carla{other}",
                             f"those need a Linux build for {f.cpu}; remove them or ask the vendor"))
        else:
            out.append(Check(name, "ok", f"{c['here']} installed, runs on Carla"))

    for bits in ("64", "32"):
        name, n = f"Windows {bits}-bit", f.windows.get(f"win{bits}", 0)
        if f.cpu != "x86_64":
            out.append(Check(name, "info", f"not on {f.cpu}: Carla's Wine bridges run only on x86-64 PCs"))
        elif not f.carla:
            out.append(_cant(name, n, "needs Carla, which isn't installed", INSTALL_HINT))
        elif not f.wine:
            out.append(_cant(name, n, "needs Wine, which isn't installed", WINE_HINT))
        elif (gap := f.bridges.get(bits)):
            out.append(_cant(name, n, gap[0], gap[1]))
        elif bits == "32" and not f.wine32_loader:
            out.append(_cant(name, n, "needs Wine's 32-bit loader, which isn't installed",
                             "sudo apt install wine32:i386"))
        else:
            out.append(Check(name, "ok", f"{n} in the Wine prefix; runs on Carla through Wine (experimental)"))

    out.append(Check("CLAP", "info", "no host runs CLAP yet (Carla 2.5.10 has no CLAP support)"))
    return out


def check_midi() -> list[Check]:
    from .hw.alsa import list_cards  # noqa: PLC0415
    from .hw.midi import MidiUnavailable, list_seq_ports  # noqa: PLC0415

    out = []
    try:
        ports = list_seq_ports()
        on_cards = [p for p in ports if p.card is not None]
        out.append(Check("ALSA sequencer", "ok", f"{len(ports)} ports, {len(on_cards)} on sound cards"))
    except MidiUnavailable as e:
        out.append(Check("ALSA sequencer", "warn", f"{e}; MIDI CC mapping is disabled",
                         "check /dev/snd/seq permissions (audio group) and that snd-seq is loaded"))
    try:
        cards = list_cards()
        out.append(Check("sound cards", "ok" if cards else "warn",
                         ", ".join(f"{c.number}:{c.id}" for c in cards) or "none found in /sys/class/sound"))
    except OSError as e:
        out.append(Check("sound cards", "warn", f"can't read sysfs: {e}"))
    return out


def check_realtime() -> list[Check]:
    out = []
    soft, hard = resource.getrlimit(resource.RLIMIT_RTPRIO)
    rtkit = _run(["pgrep", "-x", "rtkit-daemon"])[0] == 0
    if soft > 0 or rtkit:
        how = [f"RLIMIT_RTPRIO={soft}"] if soft > 0 else []
        if rtkit:
            how.append("rtkit-daemon running")
        out.append(Check("realtime", "ok", ", ".join(how)))
    else:
        out.append(Check("realtime", "warn", "no realtime priority available (RLIMIT_RTPRIO=0, no rtkit)",
                         "install rtkit, or add an @audio rtprio limit in /etc/security/limits.d/ "
                         "and join the audio group"))
    govs = sorted({_read(p) for p in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_governor")}
                  - {None})
    if govs:
        status = "ok" if govs == ["performance"] else "info"
        out.append(Check("CPU governor", status, ", ".join(govs),
                         None if status == "ok" else "'performance' avoids xruns from frequency scaling"))
    return out


def _read(p: Path) -> str | None:
    try:
        return p.read_text().strip()
    except OSError:
        return None


def check_logging(socket: str | None) -> Check:
    """What the running daemon writes to; otherwise what it would choose."""
    try:
        code, st = Client(socket, timeout=2).get("/v1/status")
        lg = (st.get("daemon") or {}).get("log") or {}
        if code == 200 and lg.get("backend") == "file":
            return Check("event log", "ok", f"JSON file at {lg.get('file')} (r7sd's Config)")
        if code == 200 and lg.get("backend") == "journal":
            return Check("event log", "ok", "systemd journal (r7sctl logs reads it)")
    except (DaemonUnavailable, OSError, ValueError):
        pass
    if JournalSink.available():
        return Check("event log", "ok", "systemd journal (r7sctl logs reads it)")
    return Check("event log", "ok", f"JSON file fallback at {default_event_file(default_state_dir())}")


def check_daemon(socket: str | None) -> list[Check]:
    out = []
    try:
        code, st = Client(socket, timeout=3).get("/v1/status")
        d = st.get("daemon", {})
        rig = st.get("activeRig")
        phase = (st.get("rigs", {}).get(rig) or {}).get("phase") if rig else None
        out.append(Check("r7sd", "ok", f"{d.get('version')} running (pid {d.get('pid')}); "
                         + (f"Rig/{rig} {phase}" if rig else "no active rig")
                         + f"; {st.get('xruns', 0)} xruns"))
        for name, h in (st.get("hosts") or {}).items():
            problems = h.get("problems") or []
            info = h.get("info") or {}
            where = f"{info.get('backend', h.get('driver'))} {info.get('version') or ''} at {info.get('path')}"
            if problems:
                out.append(Check(f"host/{name}", "fail", "; ".join(problems)))
            else:
                out.append(Check(f"host/{name}", "ok", where.replace("  ", " ")
                                 + (" (patched)" if info.get("patched") else "")))
    except DaemonUnavailable:
        out.append(Check("r7sd", "warn", "not running", "systemctl --user start r7sd, or run r7sd"))
    unit = Path("~/.config/systemd/user/r7sd.service").expanduser()
    if shutil.which("systemctl"):
        rc, txt = _run(["systemctl", "--user", "is-enabled", "r7sd"])
        if rc == 0:
            out.append(Check("systemd unit", "ok", f"r7sd.service {txt}"))
        elif unit.exists():
            out.append(Check("systemd unit", "info", "installed but not enabled",
                             "systemctl --user enable --now r7sd"))
        else:
            out.append(Check("systemd unit", "info", "not installed",
                             "cp packaging/systemd/r7sd.service ~/.config/systemd/user/"))
    return out


SYMBOL = {"ok": "✓", "warn": "!", "fail": "✗", "info": "·"}
COLOR = {"ok": "green", "warn": "yellow", "fail": "red", "info": None}


def _register_check(main: click.Group) -> None:
    @main.command("system-check")
    @click.option("-o", "--output", type=click.Choice(["text", "json"]), default="text", show_default=True)
    @click.option("--socket", envvar="R7S_SOCKET", metavar="PATH")
    def system_check(output, socket):
        """Check everything r7s needs: PipeWire/JACK, jalv, Carla, which plugin formats can run, MIDI, realtime."""
        checks: list[Check] = []
        checks += check_pipewire()
        checks.append(check_jack())
        jalv = check_jalv(None)
        checks.append(jalv)
        checks += check_carla(socket)
        checks += format_checks(gather_format_facts(jalv))
        checks += check_midi()
        checks += check_realtime()
        checks.append(check_logging(socket))
        checks += check_daemon(socket)
        failed = sum(c.status == "fail" for c in checks)
        if output == "json":
            click.echo(json.dumps({"ok": failed == 0, "checks": [asdict(c) for c in checks]}, indent=2))
        else:
            tty = sys.stdout.isatty()
            w = max(len(c.name) for c in checks)
            for c in checks:
                sym = SYMBOL[c.status]
                if tty and COLOR[c.status]:
                    sym = click.style(sym, fg=COLOR[c.status], bold=True)
                click.echo(f"{sym} {c.name:<{w}}  {c.detail}")
                if c.hint and c.status != "ok":
                    click.echo(f"  {'':<{w}}  → {c.hint}")
            warns = sum(c.status == "warn" for c in checks)
            click.echo(f"\n{failed} problem(s), {warns} warning(s)")
        sys.exit(1 if failed else 0)


def register(main: click.Group) -> None:
    _register_logs(main)
    _register_check(main)


