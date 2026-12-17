"""A fake Carla helper: speaks r7s's JSON-line protocol without Carla.

Test hooks: a `set` of symbol "_close_window" acts like the user closing the
plugin's window, "_bridge_dies" like its Wine bridge dying; the uri "urn:fail" fails to load; R7S_FAKE_FATAL=1 fails at
startup like a missing JACK server.
"""

import base64
import json
import os
import struct
import sys

loaded: dict[str, dict] = {}


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


if os.environ.get("R7S_FAKE_FATAL"):
    print("JACK server not running", file=sys.stderr, flush=True)
    send({"event": "fatal", "message": "Carla engine didn't start: no JACK?"})
    sys.exit(1)
print("noise from Carla's C code", flush=True)  # non-JSON: must land in the tail
send({"event": "ready", "sampleRate": 48000, "bufferSize": 512, "lv2Path": os.environ.get("LV2_PATH")})

for line in sys.stdin:
    c = json.loads(line)
    op = c["op"]
    if op == "add":
        if c["uri"] == "urn:fail":
            send({"reply": "error", "message": "cannot load urn:fail"})
            continue
        if c.get("state") and not os.path.exists(c["state"]):
            send({"reply": "error", "message": f"preset {c['state']}: can't read it"})
            continue
        loaded[c["id"]] = {"params": dict(c.get("params") or {}), "program": c.get("program"), "state": c.get("state")}
        send({"reply": "ok", "name": c["client"], "hasWindow": True,
              "env": {"LV2_PATH": os.environ.get("LV2_PATH")}})
    elif op == "set":
        if c["symbol"] == "_bridge_dies":  # Carla deactivates it and closes its window
            send({"event": "died", "id": c["id"], "message": "its plugin bridge stopped (it crashed or was killed)"})
        elif c["symbol"] == "_close_window":
            send({"event": "window", "id": c["id"], "open": False, "crashed": False})
        elif c["id"] not in loaded:
            send({"event": "error", "id": c["id"], "message": "not loaded"})
        else:
            loaded[c["id"]]["params"][c["symbol"]] = c["value"]
    elif op == "window":
        send({"reply": "ok"})
        send({"event": "window", "id": c["id"], "open": c["open"], "crashed": False})
    elif op == "getState":
        # Carla's form of a VST3 state whose component bytes are b"state of <id>"
        comp = f"state of {c['id']}".encode()
        acc = n = 0
        enc = []
        T = ".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+"
        for b in comp:
            acc |= b << n
            n += 8
            while n >= 6:
                enc.append(T[acc & 63])
                acc >>= 6
                n -= 6
        if n:
            enc.append(T[acc & 63])
        xml = f"<VST3PluginState><IComponent>{len(comp)}.{''.join(enc)}</IComponent></VST3PluginState>".encode() + b"\0"
        send({"reply": "ok", "chunk": base64.b64encode(b"VC2!" + struct.pack("<I", len(xml)) + xml).decode()})
    elif op == "remove":
        loaded.pop(c["id"], None)
        send({"reply": "ok"})
    elif op == "quit":
        break
