"""A fake Carla helper: speaks r7s's JSON-line protocol without Carla.

Test hooks: a `set` of symbol "_close_window" acts like the user closing the
plugin's window; the uri "urn:fail" fails to load; R7S_FAKE_FATAL=1 fails at
startup like a missing JACK server.
"""

import json
import os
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
        loaded[c["id"]] = {"params": dict(c.get("params") or {}), "program": c.get("program")}
        send({"reply": "ok", "name": c["client"], "hasWindow": True,
              "env": {"LV2_PATH": os.environ.get("LV2_PATH")}})
    elif op == "set":
        if c["symbol"] == "_close_window":
            send({"event": "window", "id": c["id"], "open": False, "crashed": False})
        elif c["id"] not in loaded:
            send({"event": "error", "id": c["id"], "message": "not loaded"})
        else:
            loaded[c["id"]]["params"][c["symbol"]] = c["value"]
    elif op == "window":
        send({"reply": "ok"})
        send({"event": "window", "id": c["id"], "open": c["open"], "crashed": False})
    elif op == "remove":
        loaded.pop(c["id"], None)
        send({"reply": "ok"})
    elif op == "quit":
        break
