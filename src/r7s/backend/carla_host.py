"""The Carla helper: one headless Carla engine, driven by r7sd over stdin.

Run as `python -m r7s.backend.carla_host`. It loads Carla's engine library
through Carla's own Python bindings (standard-library ctypes only), so this
module must not import anything outside the standard library: it may run
under a Python other than r7sd's.

Protocol: one JSON object per line.

r7sd -> helper:
    {"op": "add", "id", "client", "uri", "params": {symbol: value},
     "program": label | null, "window": bool}                  -> reply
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
"""

from __future__ import annotations

import json
import os
import queue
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


def main() -> int:
    sys.path.insert(0, BINDINGS_DIR)
    try:
        import carla_backend as cb  # noqa: PLC0415
    except ImportError as e:
        send({"event": "fatal", "message": f"Carla's Python bindings not found in {BINDINGS_DIR}: {e}"})
        return 1
    lib = os.path.join(LIB_DIR, "libcarla_standalone2.so")
    try:
        host = cb.CarlaHostDLL(lib, False)
    except OSError as e:
        send({"event": "fatal", "message": f"cannot load {lib}: {e}"})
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
        if not host.add_plugin(cb.BINARY_NATIVE, cb.PLUGIN_LV2, "", client, c["uri"], 0, None, 0):
            return {"reply": "error", "message": host.get_last_error() or f"cannot load {c['uri']}"}
        pid = host.get_current_plugin_count() - 1
        order.append(rid)
        name = host.get_plugin_info(pid)["name"]
        if name != client:  # Carla made the name unique: something else holds ours
            host.remove_plugin(pid)
            order.pop()
            return {"reply": "error", "message": f"JACK client {client!r} already exists (Carla named it {name!r})"}
        params[rid] = {}
        for i in range(host.get_parameter_count(pid)):
            sym = host.get_parameter_info(pid, i)["symbol"]
            if sym:
                params[rid][sym] = i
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
    sys.exit(main())
