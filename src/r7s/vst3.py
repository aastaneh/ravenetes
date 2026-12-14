"""VST3 and VST2 plugins: finding them and reading their metadata.

A VST3 doesn't describe itself in files r7s can read the way an LV2 bundle
does, so r7s asks Carla: the Carla helper's `--probe` mode loads the plugin
in Carla's Dummy engine (no JACK needed) and prints its ports and
parameters. Results are cached by the bundle's modification times, so each
plugin is probed once per install or upgrade.

The result is the same `Plugin` model LV2 plugins use, so validation,
parameters and port names work the same way:
- uri: the bundle's (or VST2 file's) real path; format: "vst3" or "vst2"
- audio ports `input_N`/`output_N` (Carla's JACK names), MIDI `midi_in`/
  `midi_out` (Carla's `events-in`/`events-out`; `event-in`/`event-out`
  for a Windows plugin, through the bridge)
- parameters: symbols made from their names ("Wet / Dry" -> wet_dry),
  values normalized to 0..1, as Carla exposes VST3 parameters

Functions that differ between the formats take `fmt` ("vst3" default, or
"vst2"). A VST3 is a `.vst3` bundle (or single file); a VST2 is a `.so`
(Linux) or `.dll` (Windows) file, named by its file name without the suffix.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from .lv2.model import Plugin, Port

log = logging.getLogger(__name__)

PROBE_VERSION = 5  # 5: VST2 unique IDs and programs; 4: VST2; 3: platform (Windows plugins); bump when the probe's output or the conversion changes
PROBE_TIMEOUT = 60.0
# Carla's PluginCategory values (carla_backend.py), for `plugins inspect`.
CATEGORIES = {1: "Synth", 2: "Delay", 3: "EQ", 4: "Filter", 5: "Distortion", 6: "Dynamics",
              7: "Modulator", 8: "Utility"}


class Vst3Error(Exception):
    pass


def wine_vst3_dir() -> str:
    """The Wine prefix's VST3 folder, where Windows installers put plugins."""
    prefix = os.environ.get("WINEPREFIX") or "~/.wine"
    return os.path.join(prefix, "drive_c", "Program Files", "Common Files", "VST3")


def wine_vst2_dirs() -> list[str]:
    """The Wine prefix's usual VST2 folders, 64-bit Program Files first."""
    drive = os.path.join(os.environ.get("WINEPREFIX") or "~/.wine", "drive_c")
    return [os.path.join(drive, pf, sub) for pf in ("Program Files", "Program Files (x86)")
            for sub in (os.path.join("Common Files", "VST2"), "VSTPlugins", os.path.join("Steinberg", "VstPlugins"))]


def default_paths(fmt: str = "vst3") -> list[str]:
    """$VST3_PATH/$VST_PATH, else the Linux folders, then the Wine prefix's
    (Linux plugins win by name)."""
    if (env := os.environ.get("VST3_PATH" if fmt == "vst3" else "VST_PATH")):
        return [p for p in env.split(":") if p]
    if fmt == "vst2":
        return ["~/.vst", "/usr/local/lib/vst", "/usr/lib/vst", *wine_vst2_dirs()]
    return ["~/.vst3", "/usr/local/lib/vst3", "/usr/lib/vst3", wine_vst3_dir()]


SUFFIXES = {"vst3": (".vst3",), "vst2": (".so", ".dll")}


def name_of(path: Path, fmt: str = "vst3") -> str:
    """The name a rig uses: the file or bundle name without its suffix."""
    for suffix in SUFFIXES[fmt]:
        if path.name.endswith(suffix):
            return path.name[: -len(suffix)]
    return path.name


PE_MACHINES = {0x8664: "win64", 0x014C: "win32"}


def _pe_platform(path: Path) -> str | None:
    """"win64"/"win32" for a Windows DLL (PE header), else None."""
    try:
        with path.open("rb") as f:
            head = f.read(64)
            if len(head) < 64 or head[:2] != b"MZ":
                return None
            f.seek(int.from_bytes(head[0x3C:0x40], "little"))
            pe = f.read(6)
    except OSError:
        return None
    if pe[:4] != b"PE\0\0":
        return None
    return PE_MACHINES.get(int.from_bytes(pe[4:6], "little"), "windows (unsupported CPU)")


def _elf_platform(path: Path) -> str:
    """"native" for a 64-bit Linux library, "linux32" for a 32-bit one."""
    try:
        with path.open("rb") as f:
            head = f.read(5)
    except OSError:
        return "native"
    return "linux32" if head[:4] == b"\x7fELF" and head[4] == 1 else "native"


ELF_CPUS = {0x3E: "x86_64", 0xB7: "aarch64", 0x28: "armv7l", 0x03: "i386", 0xF3: "riscv64"}
CPU_ALIASES = {"amd64": "x86_64", "arm64": "aarch64", "armv6l": "armv7l", "armv8l": "armv7l",
               "i486": "i386", "i586": "i386", "i686": "i386"}


def machine_cpu() -> str:
    """This machine's CPU, named as VST3 bundles name their Linux folders (`x86_64`, `aarch64`)."""
    import platform  # noqa: PLC0415

    m = platform.machine().lower()
    return CPU_ALIASES.get(m, m)


def elf_cpu(path: Path) -> str | None:
    """The CPU a Linux library is built for, from its ELF header; None if it isn't one."""
    try:
        with path.open("rb") as f:
            head = f.read(20)
    except OSError:
        return None
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return None
    m = int.from_bytes(head[18:20], "little" if head[5] == 1 else "big")
    return ELF_CPUS.get(m, f"machine {m:#x}")


def linux_cpus(bundle: Path) -> set[str]:
    """The CPUs a Linux plugin has builds for: a VST2 `.so`'s own, or a VST3
    bundle's `Contents/<cpu>-linux` folders."""
    if bundle.is_file():
        return {c} if (c := elf_cpu(bundle)) else set()
    try:
        return {d.name[:-len("-linux")] for d in (bundle / "Contents").iterdir() if d.name.endswith("-linux")}
    except OSError:
        return set()


def platform_of(bundle: Path) -> str:
    """"native", "win64" or "win32" ("linux32" for a 32-bit Linux VST2),
    from the plugin's binary: a VST2 file, a single-file .vst3 (the old
    Windows layout), or a bundle's Contents/<arch>-win/."""
    if bundle.is_file():
        return _pe_platform(bundle) or _elf_platform(bundle)
    for arch in ("x86_64-win", "x86-win"):
        for f in sorted((bundle / "Contents" / arch).glob("*.vst3")):
            if (kind := _pe_platform(f)) is not None:
                return kind
    return "native"


def is_path(ref: str) -> bool:
    return "/" in ref or ref.startswith("~")


def find(ref: str, paths: list[str] | None = None, fmt: str = "vst3") -> tuple[Path | None, str | None]:
    """A `vst3:`/`vst2:` value -> (plugin path, None) or (None, why). The
    value is a name (`ZamVerb` or `ZamVerb.vst3`; `Delay Lama` or `Delay
    Lama.dll`, looked up in the paths) or an absolute/`~` path."""
    label = fmt.upper()
    if is_path(ref):
        p = Path(os.path.expanduser(ref))
        if not p.is_absolute():
            return None, f"{label} path {ref!r} must be absolute (or start with ~), or just a plugin name"
        if not p.exists():
            return None, f"{label} plugin {ref!r} not found"
        return p.resolve(), None
    paths = paths if paths is not None else default_paths(fmt)
    want = name_of(Path(ref), fmt)
    have = installed(paths, fmt)
    for q in have:
        if name_of(q, fmt) == want:
            return q.resolve(), None
    import difflib  # noqa: PLC0415

    close = difflib.get_close_matches(want, sorted({name_of(q, fmt) for q in have}), n=1, cutoff=0.6)
    hint = f"; did you mean {close[0]!r}?" if close else f" ({', '.join(paths)})"
    return None, f"{label} plugin {ref!r} not found in the {label} paths{hint}"


def _bundles(d: Path, fmt: str = "vst3") -> list[Path]:
    """The plugins in a folder: VST3 bundles at its top level; VST2 files
    anywhere below it (they're often in vendor folders), skipping Carla's
    own carla.vst."""
    if fmt == "vst3":
        try:
            return [q for q in d.iterdir() if q.name.endswith(".vst3")]
        except OSError:
            return []
    out = []
    for root, dirs, files in os.walk(d):
        dirs[:] = sorted(x for x in dirs if x != "carla.vst")
        out.extend(Path(root) / f for f in sorted(files) if f.endswith(SUFFIXES["vst2"]))
    return out


def installed(paths: list[str] | None = None, fmt: str = "vst3") -> list[Path]:
    """Every plugin in the paths, earlier paths winning by name."""
    seen: dict[str, Path] = {}
    for d in paths if paths is not None else default_paths(fmt):
        for q in sorted(_bundles(Path(os.path.expanduser(d)), fmt)):
            seen.setdefault(name_of(q, fmt), q)
    return list(seen.values())


def _stamp(bundle: Path) -> str:
    """Changes whenever anything in the bundle does (an upgrade)."""
    h = hashlib.sha1()
    if bundle.is_file():
        st = bundle.stat()
        h.update(f"{st.st_mtime_ns}:{st.st_size}".encode())
        return h.hexdigest()
    for root, dirs, files in os.walk(bundle):
        dirs.sort()
        for f in sorted(files):
            try:
                st = os.stat(os.path.join(root, f))
            except OSError:
                continue
            h.update(f"{os.path.relpath(os.path.join(root, f), bundle)}:{st.st_mtime_ns}:{st.st_size}".encode())
    return h.hexdigest()


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "r7s" / "vst3"


def run_probe(bundle: Path, fmt: str = "vst3") -> dict:
    """Probe one plugin with the Carla helper (through Carla's Wine bridge
    for a Windows plugin). Tests replace this."""
    kind = platform_of(bundle)
    if kind != "native" and shutil.which(os.environ.get("R7S_WINE", "wine")) is None:
        raise Vst3Error(f"{bundle.name} is a Windows plugin, and Wine isn't installed "
                        "(sudo apt install wine wine64 wine32:i386; see r7sctl system-check)")
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = src + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
    try:
        proc = subprocess.run([sys.executable, "-m", "r7s.backend.carla_host", "--probe", str(bundle), kind, fmt],
                              capture_output=True, text=True, timeout=PROBE_TIMEOUT, env=env, check=False)
    except subprocess.TimeoutExpired as e:
        raise Vst3Error(f"probing {bundle} took over {PROBE_TIMEOUT:g}s") from e
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        tail = " / ".join(proc.stderr.strip().splitlines()[-3:])
        raise Vst3Error(f"probing {bundle} failed (exit {proc.returncode}): {tail or 'no output'}")
    data = json.loads(lines[-1])
    if "error" in data:
        raise Vst3Error(f"Carla can't load {bundle}: {data['error']}")
    return data


def to_plugin(bundle: Path, d: dict, fmt: str = "vst3") -> Plugin:
    ports: list[Port] = []
    i = 0

    def add(**kw) -> None:
        nonlocal i
        ports.append(Port(index=i, **kw))
        i += 1

    for n in range(1, d["audioIns"] + 1):
        add(symbol=f"input_{n}", name=f"input_{n}", direction="input", type="audio")
    for n in range(1, d["audioOuts"] + 1):
        add(symbol=f"output_{n}", name=f"output_{n}", direction="output", type="audio")
    # Carla gives a plugin one JACK MIDI port per direction, whatever its
    # buses: `events-in`, but `event-in` through the Wine bridge.
    events = "events" if d.get("platform", "native") == "native" else "event"
    if d["midiIns"]:
        add(symbol="midi_in", name=f"{events}-in", direction="input", type="midi")
    if d["midiOuts"]:
        add(symbol="midi_out", name=f"{events}-out", direction="output", type="midi")
    for p in d["params"]:
        props = [k for k in ("toggled", "integer", "logarithmic") if p.get(k)]
        # Values are normalized, so the plugin's unit describes the display
        # value, not the 0..1 r7s takes: keep it in the name, off the range.
        name = f"{p['name']} ({p['unit']})" if p.get("unit") else p["name"]
        add(symbol=p["symbol"], name=name, direction="input", type="control", default=p["default"],
            minimum=p["min"], maximum=p["max"], properties=props)
    category = CATEGORIES.get(d.get("category") or 0)
    return Plugin(uri=str(bundle), name=d["name"], bundle=str(bundle), format=fmt,
                  maker=d.get("maker") or None, class_id=d.get("classId"),
                  platform=d.get("platform", "native"),
                  unique_id=d.get("uniqueId") if fmt == "vst2" else None,
                  programs=list(d.get("programs") or []) if fmt == "vst2" else [],
                  classes=[category] if category else [], ui_types=[fmt] if d.get("hasWindow") else [],
                  ports=ports)


def load(bundle: Path, cache: Path | None = None, on_miss: Callable[[Path], None] | None = None,
         probe: Callable[[Path], dict] | None = None, fmt: str = "vst3") -> Plugin:
    """The plugin in a bundle (or VST2 file), from the cache or a fresh
    probe. `probe(path)` replaces the Carla probe (tests)."""
    kind = platform_of(bundle)
    if kind == "linux32":
        raise Vst3Error(f"{bundle.name} is a 32-bit Linux plugin; r7s runs 64-bit Linux plugins only")
    if kind not in ("native", "win64", "win32"):
        raise Vst3Error(f"{bundle.name} is a Windows plugin for a CPU r7s can't run ({kind})")
    cache = cache if cache is not None else cache_dir()
    key = hashlib.sha1(str(bundle).encode()).hexdigest()[:16]
    entry = cache / f"{key}.json"
    stamp = _stamp(bundle)
    try:
        cached = json.loads(entry.read_text())
        if cached.get("version") == PROBE_VERSION and cached.get("stamp") == stamp:
            return to_plugin(bundle, cached["probe"], fmt)
    except (OSError, ValueError, KeyError):
        pass
    if on_miss is not None:
        on_miss(bundle)
    data = probe(bundle) if probe is not None else run_probe(bundle, fmt)
    try:
        cache.mkdir(parents=True, exist_ok=True)
        tmp = entry.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"version": PROBE_VERSION, "stamp": stamp, "path": str(bundle), "probe": data}))
        os.replace(tmp, entry)
    except OSError as e:
        log.warning("can't cache %s metadata for %s: %s", fmt.upper(), bundle, e)
    return to_plugin(bundle, data, fmt)
