"""The Carla helper: one headless Carla engine, driven by r7sd over stdin.

Run as `python -m r7s.backend.carla_host`. It loads Carla's engine library
through Carla's own Python bindings (standard-library ctypes only), so this
module must not import anything outside the standard library: it may run
under a Python other than r7sd's.

Protocol: one JSON object per line.

r7sd -> helper:
    {"op": "add", "id", "client", "uri", "format": "lv2" | "vst3" | "vst2",
     "platform": "native" | "win64" | "win32",
     "params": {symbol: value}, "program": label | null, "window": bool}  -> reply
    (for vst3/vst2, "uri" is the plugin's path; "state" may name a .vstpreset
     (vst3) or .fxp/.fxb (vst2) whose state is loaded before "params" are set)
    {"op": "getState", "id"}                -> reply {"chunk", "params", "program", "programIndex"}:
        Carla's state, base64 (None for a VST2 without chunks), every
        parameter's value by index, and the current program (name, index)
    {"op": "set", "id", "symbol", "value"}                     (no reply)
    {"op": "window", "id", "open": bool}                       -> reply
    {"op": "remove", "id"}                                     -> reply
    {"op": "quit"}

helper -> r7sd:
    {"event": "ready", "sampleRate", "bufferSize"} | {"event": "fatal", "message"}
    {"reply": "ok" | "error", "message"?, ...}                 one per reply op, in order
    {"event": "window", "id", "open": bool, "crashed": bool}   a window opened/closed
    {"event": "error", "id"?, "message"}                       e.g. a failed `set`
    {"event": "died", "id", "message"}                         its bridge stopped: crashed

Every Carla call happens on the main thread, which also runs engine_idle():
window events and callbacks depend on it. A reader thread only queues stdin.
Carla's own C-level prints go to stderr; stdout carries only the protocol.

`--probe PATH [PLATFORM [FORMAT]]` instead prints one VST3 or VST2 plugin's
metadata as JSON and exits, using Carla's Dummy engine so it works without
JACK (r7s.vst3 caches it). PLATFORM is "native" (default), "win64" or
"win32": Windows plugins load through Carla's Wine bridge, in both modes.
FORMAT is "vst3" (default) or "vst2".
VST3 and VST2 parameters have no symbols; both modes make them from the
parameter names with `param_symbols`, so r7sd and the helper agree on them.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import queue
import re
import sys
import threading
import time

BINDINGS_DIR = os.environ.get("R7S_CARLA_BINDINGS", "/usr/share/carla")
LIB_DIR = os.environ.get("R7S_CARLA_LIB", "/usr/lib/carla")
IDLE_SECONDS = 0.03
HEALTH_SECONDS = 0.5  # how often the helper checks its plugins are still active


def _protocol_stream():
    """Keep the real stdout for the protocol; point fd 1 at stderr so prints
    from Carla's C code can't corrupt it."""
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return proto


OUT = _protocol_stream()
_out_lock = threading.Lock()


def send(obj: dict) -> None:
    with _out_lock:
        OUT.write(json.dumps(obj) + "\n")
        OUT.flush()


def symbol_for(name: str) -> str:
    """'Wet / Dry' -> 'wet_dry'; a valid LV2-style symbol."""
    sym = re.sub(r"[^0-9a-z]+", "_", name.casefold()).strip("_") or "param"
    return f"p_{sym}" if sym[0].isdigit() else sym


def param_symbols(names: list[str]) -> list[str]:
    """Symbols for a VST3's parameters in order; repeats get _2, _3, ..."""
    out, seen = [], set()
    for name in names:
        base = symbol_for(name)
        sym, n = base, 1
        while sym in seen:
            n += 1
            sym = f"{base}_{n}"
        seen.add(sym)
        out.append(sym)
    return out


def _load_carla():
    """(carla_backend module, CarlaHostDLL) or (None, why)."""
    sys.path.insert(0, BINDINGS_DIR)
    try:
        import carla_backend as cb  # noqa: PLC0415
    except ImportError as e:
        return None, f"Carla's Python bindings not found in {BINDINGS_DIR}: {e}"
    lib = os.path.join(LIB_DIR, "libcarla_standalone2.so")
    try:
        return cb, cb.CarlaHostDLL(lib, False)
    except OSError as e:
        return None, f"cannot load {lib}: {e}"


def _input_params(host, cb, pid: int) -> list[int]:
    """Indexes of the parameters r7s can set: enabled, writable inputs."""
    out = []
    for i in range(host.get_parameter_count(pid)):
        d = host.get_parameter_data(pid, i)
        if d["type"] != cb.PARAMETER_INPUT or not d["hints"] & cb.PARAMETER_IS_ENABLED:
            continue
        if d["hints"] & cb.PARAMETER_IS_READ_ONLY:
            continue
        out.append(i)
    return out


def _binary_type(cb, platform: str | None) -> int:
    """Carla's binary type: Windows plugins run in its Wine bridge."""
    return {"win64": cb.BINARY_WIN64, "win32": cb.BINARY_WIN32}.get(platform or "native", cb.BINARY_NATIVE)


BRIDGES = {"win64": ("carla-bridge-win64.exe", "jackbridge-wine64.dll", "carla-bridge-wine64"),
           "win32": ("carla-bridge-win32.exe", "jackbridge-wine32.dll", "carla-bridge-win32 carla-bridge-wine32")}
WINE32_LOADER = os.environ.get("R7S_WINE32", "/usr/lib/i386-linux-gnu/wine/wine")
WINE64_DIR = "/usr/lib/x86_64-linux-gnu/wine"
WINE32_LAUNCHER = """#!/bin/sh
# Written by r7s's Carla helper: how Carla starts 32-bit Windows plugin
# bridges. Ubuntu's `wine` runs 32-bit programs inside a 64-bit process
# (WoW64), where Carla's 32-bit jackbridge can't load; Wine's classic 32-bit
# loader can. It has to share the prefix's 64-bit wineserver and desktop
# process (explorer.exe), so this starts them first when they aren't running.
"{w64}/wineserver" -p 30 2>/dev/null
if ! "{w64}/wine" tasklist.exe 2>/dev/null | grep -qi '^explorer.exe'; then
    setsid "{w64}/wine" explorer.exe /desktop >/dev/null 2>&1 &
    sleep 1
fi
exec "{w32}" "$@"
"""
# Carla runs 64-bit bridges with the `wine64` next to `wine`. Wine's loader
# finds its files from the path it was started by, so this can't be a link.
WINE64_LAUNCHER = """#!/bin/sh
exec "{w64}/wine" "$@"
"""


def bridge_missing(platform: str | None) -> str | None:
    """Why Carla can't run a plugin of this platform, or None."""
    files = BRIDGES.get(platform or "native")
    if files is None:
        return None
    missing = [f for f in files[:2] if not os.path.exists(os.path.join(LIB_DIR, f))]
    if not missing:
        return None
    return (f"Carla's {platform} Windows bridge isn't installed ({', '.join(missing)} missing from {LIB_DIR}): "
            f"sudo apt install {files[2]}; see r7sctl system-check")


def wine_launcher() -> str:
    """The `wine` Carla should run: on systems with Wine's classic 32-bit
    loader, a launcher (written to a runtime folder, with a `wine64` script
    next to it that Carla uses for 64-bit bridges) that runs 32-bit bridges
    with that loader; else plain `wine`. $R7S_WINE overrides it."""
    if os.environ.get("R7S_WINE"):
        return os.environ["R7S_WINE"]
    w64 = os.path.join(WINE64_DIR, "wine")
    if not (os.access(WINE32_LOADER, os.X_OK) and os.access(w64, os.X_OK)):
        return "wine"
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/r7s-{os.getuid()}"
    d = os.path.join(base, "r7s-wine")
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        for name, text in (("wine64", WINE64_LAUNCHER), ("wine", WINE32_LAUNCHER)):
            path = os.path.join(d, name)
            tmp = f"{path}.{os.getpid()}"
            with open(tmp, "w") as f:
                f.write(text.format(w64=WINE64_DIR, w32=WINE32_LOADER))
            os.chmod(tmp, 0o755)
            os.replace(tmp, path)
    except OSError as e:
        print(f"[r7s] can't write the 32-bit Wine launcher in {d}: {e}", file=sys.stderr)
        return "wine"
    return path


def _wine_options(cb, host) -> None:
    """How Carla runs Windows plugins: `wine_launcher()`, the prefix that
    holds the plugin's file, else $WINEPREFIX or ~/.wine."""
    host.set_engine_option(cb.ENGINE_OPTION_WINE_EXECUTABLE, 0, wine_launcher())
    host.set_engine_option(cb.ENGINE_OPTION_WINE_AUTO_PREFIX, 1, "")
    host.set_engine_option(cb.ENGINE_OPTION_WINE_FALLBACK_PREFIX, 0,
                           os.environ.get("WINEPREFIX") or os.path.expanduser("~/.wine"))


def _plugin_type(cb, fmt: str | None) -> int:
    return cb.PLUGIN_VST2 if fmt == "vst2" else cb.PLUGIN_VST3


def _vst3_symbols(host, cb, pid: int) -> dict[str, int]:
    """Symbols for a VST3's or VST2's parameters, made from their names."""
    idx = _input_params(host, cb, pid)
    names = [host.get_parameter_info(pid, i)["name"] for i in idx]
    return dict(zip(param_symbols(names), idx))


def vst3_class_id(bundle: str) -> str | None:
    """The plugin's processor class ID (32 hex chars), straight from its VST3
    factory: .vstpreset files name it, and Carla doesn't report it."""
    d = os.path.join(bundle, "Contents", f"{platform.machine()}-linux")
    try:
        sos = sorted(f for f in os.listdir(d) if f.endswith(".so"))
    except OSError:
        return None
    if not sos:
        return None
    stem = os.path.basename(bundle.rstrip("/"))[: -len(".vst3")] + ".so"
    try:
        lib = ctypes.CDLL(os.path.join(d, stem if stem in sos else sos[0]))
        entry = getattr(lib, "ModuleEntry", None)
        if entry is not None:
            entry.restype, entry.argtypes = ctypes.c_bool, [ctypes.c_void_p]
            entry(None)
        lib.GetPluginFactory.restype = ctypes.c_void_p
        factory = lib.GetPluginFactory()
    except (OSError, AttributeError):
        return None
    if not factory:
        return None

    class PClassInfo(ctypes.Structure):
        _fields_ = [("cid", ctypes.c_ubyte * 16), ("cardinality", ctypes.c_int32),
                    ("category", ctypes.c_char * 32), ("name", ctypes.c_char * 64)]

    # IPluginFactory's vtable: queryInterface, addRef, release, getFactoryInfo, countClasses, getClassInfo
    vtable = ctypes.cast(ctypes.cast(factory, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    count = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p)(vtable[4])(factory)
    get_info = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32, ctypes.POINTER(PClassInfo))(vtable[5])
    found = None
    for i in range(count):
        info = PClassInfo()
        if get_info(factory, i, ctypes.byref(info)) == 0 and info.category == b"Audio Module Class":
            found = bytes(info.cid).hex().upper()  # FUID::toString on Linux: bytes in order
            break
    ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(vtable[2])(factory)  # release
    return found


def discovery_unique_id(path: str, platform: str) -> int | None:
    """A bridged VST2's unique ID, from Carla's discovery tool (the bridge
    reports 0). None if the tool isn't there or doesn't say."""
    tool = os.path.join(LIB_DIR, f"carla-discovery-{platform}.exe")
    if platform not in BRIDGES or not os.path.exists(tool):
        return None
    wine = wine_launcher()
    if platform == "win64" and os.path.exists(wine + "64"):
        wine += "64"
    import subprocess  # noqa: PLC0415

    try:
        out = subprocess.run([wine, tool, "vst2", path], capture_output=True, text=True, timeout=60,
                             check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"carla-discovery::uniqueId::(-?\d+)", out)
    return int(m.group(1)) & 0xFFFFFFFF if m else None


def _no_network(cb, host) -> None:
    """Turn off Carla's OSC remote control. It's on by default and listens on
    every interface (TCP and UDP from port 22752); r7s talks to Carla over
    stdin/stdout, and bridges over shared memory, so nothing needs it. Carla's
    children (bridges, and through the Wine launcher wineserver) would also
    inherit the open sockets."""
    host.set_engine_option(cb.ENGINE_OPTION_OSC_ENABLED, 0, "")
    host.set_engine_option(cb.ENGINE_OPTION_OSC_PORT_TCP, -1, "")
    host.set_engine_option(cb.ENGINE_OPTION_OSC_PORT_UDP, -1, "")


def probe(path: str, platform: str = "native", fmt: str = "vst3") -> int:
    # The class ID is only a VST3's, and a Windows DLL can't be loaded here.
    class_id = vst3_class_id(path) if platform == "native" and fmt == "vst3" else None
    if (why := bridge_missing(platform)) is not None:
        send({"error": why})
        return 1
    cb, host = _load_carla()
    if cb is None:
        send({"error": host})
        return 1
    host.set_engine_option(cb.ENGINE_OPTION_PROCESS_MODE, cb.ENGINE_PROCESS_MODE_CONTINUOUS_RACK, "")
    host.set_engine_option(cb.ENGINE_OPTION_PATH_BINARIES, 0, LIB_DIR)
    _wine_options(cb, host)
    _no_network(cb, host)
    if not host.engine_init("Dummy", "r7s-probe"):
        send({"error": f"Carla's engine didn't start: {host.get_last_error()}"})
        return 1
    try:
        if not host.add_plugin(_binary_type(cb, platform), _plugin_type(cb, fmt), path, "probe", "", 0, None, 0):
            send({"error": host.get_last_error() or f"Carla can't load {path}"})
            return 1
        info = host.get_plugin_info(0)
        params = []
        for sym, i in _vst3_symbols(host, cb, 0).items():
            pi, pd, pr = host.get_parameter_info(0, i), host.get_parameter_data(0, i), host.get_parameter_ranges(0, i)
            params.append({
                "index": i, "symbol": sym, "name": pi["name"], "unit": (pi["unit"] or "").strip() or None,
                "min": pr["min"], "max": pr["max"], "default": pr["def"],
                "toggled": bool(pd["hints"] & cb.PARAMETER_IS_BOOLEAN),
                "integer": bool(pd["hints"] & cb.PARAMETER_IS_INTEGER),
                "logarithmic": bool(pd["hints"] & cb.PARAMETER_IS_LOGARITHMIC),
            })
        audio, midi = host.get_audio_port_count_info(0), host.get_midi_port_count_info(0)
        vst2 = {}
        if fmt == "vst2":
            uid = info["uniqueId"] or (discovery_unique_id(path, platform) if platform != "native" else None)
            vst2 = {"uniqueId": uid or None,
                    "programs": [n for i in range(host.get_program_count(0)) if (n := host.get_program_name(0, i))]}
        send({**vst2,
            "name": info["label"] or info["name"], "maker": info["maker"], "category": info["category"],
            "classId": class_id, "platform": platform,
            "hasWindow": bool(info["hints"] & cb.PLUGIN_HAS_CUSTOM_UI),
            "audioIns": audio["ins"], "audioOuts": audio["outs"], "midiIns": midi["ins"], "midiOuts": midi["outs"],
            "params": params,
        })
        return 0
    finally:
        host.remove_all_plugins()
        host.engine_close()


def main() -> int:
    cb, host = _load_carla()
    if cb is None:
        send({"event": "fatal", "message": host})
        return 1

    order: list[str] = []  # r7s ids in Carla plugin-index order
    formats: dict[str, str] = {}  # id -> "lv2" | "vst3" | "vst2"
    params: dict[str, dict[str, int]] = {}  # id -> symbol -> Carla parameter index
    requested: dict[str, bool] = {}  # id -> window state r7sd last asked for

    dead: set[str] = set()  # ids already reported as died

    def check_alive(pid: int) -> bool:
        """A bridged plugin whose process died stays loaded, deactivated, with
        no error callback; r7s never deactivates plugins, so inactive = dead."""
        rid = order[pid]
        if rid in dead:
            return False
        if host.get_internal_parameter_value(pid, cb.PARAMETER_ACTIVE) >= 0.5:
            return True
        dead.add(rid)
        send({"event": "died", "id": rid,
              "message": "its plugin bridge stopped (it crashed or was killed)"})
        return False

    def on_event(handle, action, plugin_id, v1, v2, v3, vf, vs):
        if action == cb.ENGINE_CALLBACK_UI_STATE_CHANGED and 0 <= plugin_id < len(order):
            if v1 != 1 and not check_alive(plugin_id):
                return  # the window went with the bridge: report the death, not a close
            send({"event": "window", "id": order[plugin_id], "open": v1 == 1, "crashed": v1 == -1})

    host.set_engine_callback(on_event)
    host.set_engine_option(cb.ENGINE_OPTION_PROCESS_MODE, cb.ENGINE_PROCESS_MODE_MULTIPLE_CLIENTS, "")
    host.set_engine_option(cb.ENGINE_OPTION_PATH_BINARIES, 0, LIB_DIR)
    host.set_engine_option(cb.ENGINE_OPTION_PATH_RESOURCES, 0, os.path.join(LIB_DIR, "resources"))
    _wine_options(cb, host)
    _no_network(cb, host)
    if not host.engine_init("JACK", os.environ.get("R7S_CARLA_CLIENT", "r7s-carla")):
        send({"event": "fatal", "message": f"Carla engine didn't start: {host.get_last_error() or 'no JACK?'}"})
        return 1
    send({"event": "ready", "sampleRate": host.get_sample_rate(), "bufferSize": host.get_buffer_size()})

    cmds: queue.Queue = queue.Queue()

    def reader() -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                cmds.put(json.loads(line))
            except ValueError:
                send({"event": "error", "message": f"bad command: {line[:200]}"})
        cmds.put({"op": "quit"})  # stdin EOF: r7sd is gone

    threading.Thread(target=reader, name="stdin", daemon=True).start()

    def index(rid: str) -> int:
        return order.index(rid)

    def set_param(rid: str, symbol: str, value: float) -> str | None:
        i = params[rid].get(symbol)
        if i is None:
            return f"{rid} has no parameter {symbol!r}"
        host.set_parameter_value(index(rid), i, float(value))
        return None

    def add(c: dict) -> dict:
        rid, client = c["id"], c["client"]
        if rid in order:
            return {"reply": "error", "message": f"{rid} is already loaded"}
        vst3 = c.get("format") in ("vst3", "vst2")  # parameters by name
        if (why := bridge_missing(c.get("platform"))) is not None:
            return {"reply": "error", "message": why}
        if vst3:
            ok = host.add_plugin(_binary_type(cb, c.get("platform")), _plugin_type(cb, c.get("format")), c["uri"],
                                 client, "", 0, None, 0)
        else:
            ok = host.add_plugin(cb.BINARY_NATIVE, cb.PLUGIN_LV2, "", client, c["uri"], 0, None, 0)
        if not ok:
            return {"reply": "error", "message": host.get_last_error() or f"cannot load {c['uri']}"}
        pid = host.get_current_plugin_count() - 1
        order.append(rid)
        name = host.get_plugin_info(pid)["name"]
        if name != client:  # Carla made the name unique: something else holds ours
            host.remove_plugin(pid)
            order.pop()
            return {"reply": "error", "message": f"JACK client {client!r} already exists (Carla named it {name!r})"}
        params[rid] = {}
        formats[rid] = c.get("format") or "lv2"
        if formats[rid] == "vst2" and host.get_plugin_info(pid)["optionsAvailable"] & cb.PLUGIN_OPTION_USE_CHUNKS:
            host.set_option(pid, cb.PLUGIN_OPTION_USE_CHUNKS, True)  # off with options 0: no state in or out
        if vst3:
            params[rid] = _vst3_symbols(host, cb, pid)
        else:
            for i in range(host.get_parameter_count(pid)):
                sym = host.get_parameter_info(pid, i)["symbol"]
                if sym:
                    params[rid][sym] = i
        if c.get("format") == "vst3" and c.get("state"):
            from ..vstpreset import PresetError, read, to_carla  # noqa: PLC0415

            try:
                host.set_chunk_data(pid, to_carla(read(c["state"])))
            except PresetError as e:
                remove(rid)
                return {"reply": "error", "message": f"preset {c['state']}: {e}"}
        if (c.get("format") == "vst2" and c.get("state")
                and (err := load_fx(pid, c["state"], c.get("platform") or "native")) is not None):
            remove(rid)
            return {"reply": "error", "message": f"preset {c['state']}: {err}"}
        if c.get("program"):
            names = [host.get_program_name(pid, i) for i in range(host.get_program_count(pid))]
            if c["program"] not in names:
                remove(rid)
                return {"reply": "error", "message": f"no preset {c['program']!r}; Carla has {names}"}
            host.set_program(pid, names.index(c["program"]))
        for sym, val in (c.get("params") or {}).items():
            if (err := set_param(rid, sym, val)) is not None:
                send({"event": "error", "id": rid, "message": err})
        hints = host.get_plugin_info(pid)["hints"]
        reply = {"reply": "ok", "name": name, "hasWindow": bool(hints & cb.PLUGIN_HAS_CUSTOM_UI)}
        if c.get("window") and reply["hasWindow"]:
            requested[rid] = True
            host.show_custom_ui(pid, True)
        return reply

    def load_fx(pid: int, path: str, platform: str) -> str | None:
        """Load a .fxp/.fxb into a VST2: a chunk Carla applies, or values
        set one by one (r7s.fxp.to_carla says which)."""
        import base64  # noqa: PLC0415

        from ..fxp import PresetError, read, splice_program, to_carla  # noqa: PLC0415

        try:
            preset = read(path)
            how = to_carla(preset, platform)
        except PresetError as e:
            return str(e)
        if "chunk" in how:
            if not host.get_plugin_info(pid)["optionsEnabled"] & cb.PLUGIN_OPTION_USE_CHUNKS:
                return "it holds a chunk of plugin state, and this plugin only takes parameter values"
            if preset.kind == "FPCh":  # a program chunk: into the plugin's own bank, if its layout allows
                host.prepare_for_save(pid)
                if (state := host.get_chunk_data(pid)):
                    how = splice_program(preset, base64.b64decode(state), platform, host.get_program_count(pid),
                                         max(host.get_current_program_index(pid), 0)) or how
            host.set_chunk_data(pid, how["chunk"])
            if how.get("program") is not None and 0 <= how["program"] < host.get_program_count(pid):
                host.set_program(pid, how["program"])
            return None
        for i, v in enumerate(how["params"][: host.get_parameter_count(pid)]):
            host.set_parameter_value(pid, i, float(v))
        return None

    def get_state(rid: str) -> dict:
        pid = index(rid)
        host.prepare_for_save(pid)  # a bridged plugin's state is empty until the bridge saves it
        chunk = None
        if formats.get(rid) != "vst2" or host.get_plugin_info(pid)["optionsEnabled"] & cb.PLUGIN_OPTION_USE_CHUNKS:
            chunk = host.get_chunk_data(pid) or None
        if chunk is None and formats.get(rid) != "vst2":
            return {"reply": "error", "message": f"Carla returned no state for {rid}"}
        prog = host.get_current_program_index(pid)
        return {"reply": "ok", "chunk": chunk,
                "params": [host.get_current_parameter_value(pid, i) for i in range(host.get_parameter_count(pid))],
                "program": host.get_program_name(pid, prog) if prog >= 0 else None, "programIndex": prog}

    def remove(rid: str) -> None:
        pid = index(rid)
        if requested.pop(rid, False):
            host.show_custom_ui(pid, False)
        host.remove_plugin(pid)  # later plugins move down one index
        order.pop(pid)
        dead.discard(rid)
        params.pop(rid, None)
        formats.pop(rid, None)

    def handle(c: dict) -> bool:
        op = c.get("op")
        try:
            if op == "set":
                if c.get("id") not in order:
                    send({"event": "error", "id": c.get("id"), "message": "not loaded"})
                elif (err := set_param(c["id"], c["symbol"], c["value"])) is not None:
                    send({"event": "error", "id": c["id"], "message": err})
            elif op == "add":
                send(add(c))
            elif op == "window":
                rid = c["id"]
                if rid not in order:
                    send({"reply": "error", "message": f"{rid} is not loaded"})
                else:
                    requested[rid] = bool(c["open"])
                    host.show_custom_ui(index(rid), bool(c["open"]))
                    send({"reply": "ok"})
            elif op == "getState":
                rid = c["id"]
                if rid not in order:
                    send({"reply": "error", "message": f"{rid} is not loaded"})
                else:
                    send(get_state(rid))
            elif op == "remove":
                if c["id"] in order:
                    remove(c["id"])
                send({"reply": "ok"})
            elif op == "quit":
                return False
            else:
                send({"reply": "error", "message": f"unknown op {op!r}"})
        except (KeyError, TypeError, ValueError) as e:
            send({"reply": "error", "message": f"bad {op} command: {e}"} if op != "set"
                 else {"event": "error", "message": f"bad set command: {e}"})
        return True

    running = True
    next_check = time.monotonic() + HEALTH_SECONDS
    while running:
        try:
            c = cmds.get(timeout=IDLE_SECONDS)
            running = handle(c)
            while running:  # drain a burst (CC sweeps) before idling
                running = handle(cmds.get_nowait())
        except queue.Empty:
            pass
        host.engine_idle()
        if time.monotonic() >= next_check:
            next_check = time.monotonic() + HEALTH_SECONDS
            for pid in range(len(order)):
                check_alive(pid)

    while order:  # remove() shortens the list
        remove(order[-1])
    host.engine_close()
    return 0


if __name__ == "__main__":
    if 3 <= len(sys.argv) <= 5 and sys.argv[1] == "--probe":
        sys.exit(probe(*sys.argv[2:]))
    sys.exit(main())
