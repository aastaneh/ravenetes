"""The Carla helper: one headless Carla engine, driven by r7sd over stdin.

Run as `python -m r7s.backend.carla_host`. It loads Carla's engine library
through Carla's own Python bindings (standard-library ctypes only), so this
module must not import anything outside the standard library: it may run
under a Python other than r7sd's.

Protocol: one JSON object per line.

r7sd -> helper:
    {"op": "add", "id", "client", "uri", "format": "lv2" | "vst3",
     "params": {symbol: value}, "program": label | null, "window": bool}  -> reply
    (for vst3, "uri" is the bundle's path, and "state" may name a .vstpreset
     whose state is loaded before "params" are set)
    {"op": "getState", "id"}                                   -> reply {"chunk"}: Carla's state, base64
    {"op": "set", "id", "symbol", "value"}                     (no reply)
    {"op": "window", "id", "open": bool}                       -> reply
    {"op": "remove", "id"}                                     -> reply
    {"op": "quit"}

helper -> r7sd:
    {"event": "ready", "sampleRate", "bufferSize"} | {"event": "fatal", "message"}
    {"reply": "ok" | "error", "message"?, ...}                 one per reply op, in order
    {"event": "window", "id", "open": bool, "crashed": bool}   a window opened/closed
    {"event": "error", "id"?, "message"}                       e.g. a failed `set`

Every Carla call happens on the main thread, which also runs engine_idle():
window events and callbacks depend on it. A reader thread only queues stdin.
Carla's own C-level prints go to stderr; stdout carries only the protocol.

`--probe PATH [PLATFORM]` instead prints one VST3 plugin's metadata as JSON
and exits, using Carla's Dummy engine so it works without JACK (r7s.vst3
caches it). PLATFORM is "native" (default), "win64" or "win32": Windows
plugins load through Carla's Wine bridge, in both modes.
VST3 parameters have no symbols; both modes make them from the parameter
names with `param_symbols`, so r7sd and the helper agree on them.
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

BINDINGS_DIR = os.environ.get("R7S_CARLA_BINDINGS", "/usr/share/carla")
LIB_DIR = os.environ.get("R7S_CARLA_LIB", "/usr/lib/carla")
IDLE_SECONDS = 0.03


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


def _wine_options(cb, host) -> None:
    """How Carla runs Windows plugins: the `wine` on PATH (or $R7S_WINE),
    the prefix that holds the plugin's file, else $WINEPREFIX or ~/.wine."""
    host.set_engine_option(cb.ENGINE_OPTION_WINE_EXECUTABLE, 0, os.environ.get("R7S_WINE", "wine"))
    host.set_engine_option(cb.ENGINE_OPTION_WINE_AUTO_PREFIX, 1, "")
    host.set_engine_option(cb.ENGINE_OPTION_WINE_FALLBACK_PREFIX, 0,
                           os.environ.get("WINEPREFIX") or os.path.expanduser("~/.wine"))


def _vst3_symbols(host, cb, pid: int) -> dict[str, int]:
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


def probe(path: str, platform: str = "native") -> int:
    class_id = vst3_class_id(path) if platform == "native" else None  # a Windows DLL can't be loaded here
    cb, host = _load_carla()
    if cb is None:
        send({"error": host})
        return 1
    host.set_engine_option(cb.ENGINE_OPTION_PROCESS_MODE, cb.ENGINE_PROCESS_MODE_CONTINUOUS_RACK, "")
    host.set_engine_option(cb.ENGINE_OPTION_PATH_BINARIES, 0, LIB_DIR)
    _wine_options(cb, host)
    if not host.engine_init("Dummy", "r7s-probe"):
        send({"error": f"Carla's engine didn't start: {host.get_last_error()}"})
        return 1
    try:
        if not host.add_plugin(_binary_type(cb, platform), cb.PLUGIN_VST3, path, "probe", "", 0, None, 0):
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
        send({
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
    params: dict[str, dict[str, int]] = {}  # id -> symbol -> Carla parameter index
    requested: dict[str, bool] = {}  # id -> window state r7sd last asked for

    def on_event(handle, action, plugin_id, v1, v2, v3, vf, vs):
        if action == cb.ENGINE_CALLBACK_UI_STATE_CHANGED and 0 <= plugin_id < len(order):
            send({"event": "window", "id": order[plugin_id], "open": v1 == 1, "crashed": v1 == -1})

    host.set_engine_callback(on_event)
    host.set_engine_option(cb.ENGINE_OPTION_PROCESS_MODE, cb.ENGINE_PROCESS_MODE_MULTIPLE_CLIENTS, "")
    host.set_engine_option(cb.ENGINE_OPTION_PATH_BINARIES, 0, LIB_DIR)
    host.set_engine_option(cb.ENGINE_OPTION_PATH_RESOURCES, 0, os.path.join(LIB_DIR, "resources"))
    _wine_options(cb, host)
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
        vst3 = c.get("format") == "vst3"
        if vst3:
            ok = host.add_plugin(_binary_type(cb, c.get("platform")), cb.PLUGIN_VST3, c["uri"], client, "", 0, None, 0)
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
        if vst3:
            params[rid] = _vst3_symbols(host, cb, pid)
        else:
            for i in range(host.get_parameter_count(pid)):
                sym = host.get_parameter_info(pid, i)["symbol"]
                if sym:
                    params[rid][sym] = i
        if vst3 and c.get("state"):
            from ..vstpreset import PresetError, read, to_carla  # noqa: PLC0415

            try:
                host.set_chunk_data(pid, to_carla(read(c["state"])))
            except PresetError as e:
                remove(rid)
                return {"reply": "error", "message": f"preset {c['state']}: {e}"}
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

    def remove(rid: str) -> None:
        pid = index(rid)
        if requested.pop(rid, False):
            host.show_custom_ui(pid, False)
        host.remove_plugin(pid)  # later plugins move down one index
        order.pop(pid)
        params.pop(rid, None)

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
                    chunk = host.get_chunk_data(index(rid))
                    send({"reply": "ok", "chunk": chunk} if chunk else
                         {"reply": "error", "message": f"Carla returned no state for {rid}"})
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
    while running:
        try:
            c = cmds.get(timeout=IDLE_SECONDS)
            running = handle(c)
            while running:  # drain a burst (CC sweeps) before idling
                running = handle(cmds.get_nowait())
        except queue.Empty:
            pass
        host.engine_idle()

    while order:  # remove() shortens the list
        remove(order[-1])
    host.engine_close()
    return 0


if __name__ == "__main__":
    if len(sys.argv) in (3, 4) and sys.argv[1] == "--probe":
        sys.exit(probe(sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else "native"))
    sys.exit(main())
