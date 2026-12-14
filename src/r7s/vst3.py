"""VST3 plugins: finding their bundles and reading their metadata.

A VST3 doesn't describe itself in files r7s can read the way an LV2 bundle
does, so r7s asks Carla: the Carla helper's `--probe` mode loads the plugin
in Carla's Dummy engine (no JACK needed) and prints its ports and
parameters. Results are cached by the bundle's modification times, so each
plugin is probed once per install or upgrade.

The result is the same `Plugin` model LV2 plugins use, so validation,
parameters and port names work the same way:
- uri: the bundle's real path; format: "vst3"
- audio ports `input_N`/`output_N` (Carla's JACK names), MIDI `midi_in`/
  `midi_out` (Carla's `events-in`/`events-out`)
- parameters: symbols made from their names ("Wet / Dry" -> wet_dry),
  values normalized to 0..1, as Carla exposes VST3 parameters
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

PROBE_VERSION = 3  # 3: platform (Windows plugins); bump when the probe's output or the conversion changes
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


def default_paths() -> list[str]:
    """$VST3_PATH, else the Linux folders, then the Wine prefix's (Linux
    plugins win by name)."""
    if (env := os.environ.get("VST3_PATH")):
        return [p for p in env.split(":") if p]
    return ["~/.vst3", "/usr/local/lib/vst3", "/usr/lib/vst3", wine_vst3_dir()]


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


def platform_of(bundle: Path) -> str:
    """"native", "win64" or "win32", from the plugin's binary: a single-file
    .vst3 (the old Windows layout), or a bundle's Contents/<arch>-win/."""
    if bundle.is_file():
        return _pe_platform(bundle) or "native"
    for arch in ("x86_64-win", "x86-win"):
        for f in sorted((bundle / "Contents" / arch).glob("*.vst3")):
            if (kind := _pe_platform(f)) is not None:
                return kind
    return "native"


def is_path(ref: str) -> bool:
    return "/" in ref or ref.startswith("~")


def find(ref: str, paths: list[str] | None = None) -> tuple[Path | None, str | None]:
    """A `vst3:` value -> (bundle, None) or (None, why). The value is a name
    (`ZamVerb` or `ZamVerb.vst3`, looked up in the VST3 paths) or an
    absolute/`~` path."""
    if is_path(ref):
        p = Path(os.path.expanduser(ref))
        if not p.is_absolute():
            return None, f"VST3 path {ref!r} must be absolute (or start with ~), or just a plugin name"
        if not p.exists():
            return None, f"VST3 plugin {ref!r} not found"
        return p.resolve(), None
    paths = paths if paths is not None else default_paths()
    name = ref if ref.endswith(".vst3") else f"{ref}.vst3"
    for d in paths:
        p = Path(os.path.expanduser(d)) / name
        if p.exists():
            return p.resolve(), None
    known = sorted({q.name[:-5] for d in paths for q in _bundles(Path(os.path.expanduser(d)))})
    import difflib  # noqa: PLC0415

    close = difflib.get_close_matches(ref.removesuffix(".vst3"), known, n=1, cutoff=0.6)
    hint = f"; did you mean {close[0]!r}?" if close else f" ({', '.join(paths)})"
    return None, f"VST3 plugin {ref!r} not found in the VST3 paths{hint}"


def _bundles(d: Path) -> list[Path]:
    try:
        return [q for q in d.iterdir() if q.name.endswith(".vst3")]
    except OSError:
        return []


def installed(paths: list[str] | None = None) -> list[Path]:
    """Every VST3 bundle in the paths, earlier paths winning by name."""
    seen: dict[str, Path] = {}
    for d in paths if paths is not None else default_paths():
        for q in sorted(_bundles(Path(os.path.expanduser(d)))):
            seen.setdefault(q.name, q)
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


def run_probe(bundle: Path) -> dict:
    """Probe one bundle with the Carla helper (through Carla's Wine bridge
    for a Windows plugin). Tests replace this."""
    kind = platform_of(bundle)
    if kind != "native" and shutil.which(os.environ.get("R7S_WINE", "wine")) is None:
        raise Vst3Error(f"{bundle.name} is a Windows plugin, and Wine isn't installed "
                        "(sudo apt install wine wine64 wine32:i386; see r7sctl system-check)")
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = src + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
    try:
        proc = subprocess.run([sys.executable, "-m", "r7s.backend.carla_host", "--probe", str(bundle), kind],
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


def to_plugin(bundle: Path, d: dict) -> Plugin:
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
    # Carla gives a VST3 one JACK MIDI port per direction, whatever its buses.
    if d["midiIns"]:
        add(symbol="midi_in", name="events-in", direction="input", type="midi")
    if d["midiOuts"]:
        add(symbol="midi_out", name="events-out", direction="output", type="midi")
    for p in d["params"]:
        props = [k for k in ("toggled", "integer", "logarithmic") if p.get(k)]
        # Values are normalized, so the plugin's unit describes the display
        # value, not the 0..1 r7s takes: keep it in the name, off the range.
        name = f"{p['name']} ({p['unit']})" if p.get("unit") else p["name"]
        add(symbol=p["symbol"], name=name, direction="input", type="control", default=p["default"],
            minimum=p["min"], maximum=p["max"], properties=props)
    category = CATEGORIES.get(d.get("category") or 0)
    return Plugin(uri=str(bundle), name=d["name"], bundle=str(bundle), format="vst3",
                  maker=d.get("maker") or None, class_id=d.get("classId"),
                  platform=d.get("platform", "native"),
                  classes=[category] if category else [], ui_types=["vst3"] if d.get("hasWindow") else [],
                  ports=ports)


def load(bundle: Path, cache: Path | None = None, on_miss: Callable[[Path], None] | None = None,
         probe: Callable[[Path], dict] | None = None) -> Plugin:
    """The plugin in a bundle, from the cache or a fresh probe."""
    kind = platform_of(bundle)
    if kind not in ("native", "win64"):
        raise Vst3Error(f"{bundle.name} is a {kind} Windows plugin; r7s runs 64-bit Windows plugins only, for now")
    cache = cache if cache is not None else cache_dir()
    key = hashlib.sha1(str(bundle).encode()).hexdigest()[:16]
    entry = cache / f"{key}.json"
    stamp = _stamp(bundle)
    try:
        cached = json.loads(entry.read_text())
        if cached.get("version") == PROBE_VERSION and cached.get("stamp") == stamp:
            return to_plugin(bundle, cached["probe"])
    except (OSError, ValueError, KeyError):
        pass
    if on_miss is not None:
        on_miss(bundle)
    data = (probe or run_probe)(bundle)
    try:
        cache.mkdir(parents=True, exist_ok=True)
        tmp = entry.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"version": PROBE_VERSION, "stamp": stamp, "path": str(bundle), "probe": data}))
        os.replace(tmp, entry)
    except OSError as e:
        log.warning("can't cache VST3 metadata for %s: %s", bundle, e)
    return to_plugin(bundle, data)
