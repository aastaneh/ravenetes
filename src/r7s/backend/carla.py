"""Carla backend: plugins run inside Carla's engine, in r7s's own helper.

The helper (`r7s.backend.carla_host`) loads Carla's engine library and takes
JSON-line commands on stdin, the same contract as jalv (docs/DESIGN.md,
Carla spike). Carla runs in multiple-clients mode, so every plugin is its own
JACK client named `r7s-<id>` whether it shares a helper or not:

- `process: shared`: one helper per PluginHost; an instance is a slot in it.
  Windows (bridged) plugins are the exception: each gets a helper of its own,
  so a failure in Carla's bridge code takes down one plugin, not the host
  (docs/DESIGN.md, "Isolating Windows plugins").
- `process: perPlugin`: one helper per plugin, like jalv.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from .base import BackendError, InstanceSpec

log = logging.getLogger(__name__)

LIB_DIR = Path(os.environ.get("R7S_CARLA_LIB", "/usr/lib/carla"))
BINDINGS_DIR = Path(os.environ.get("R7S_CARLA_BINDINGS", "/usr/share/carla"))
LIBRARY = LIB_DIR / "libcarla_standalone2.so"
BINDINGS = BINDINGS_DIR / "carla_backend.py"
INSTALL_HINT = "install Carla: sudo apt install carla python3-pyqt5"
START_TIMEOUT = 15.0
REPLY_TIMEOUT = 10.0


def display_available(env: dict[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return bool(env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"))


class Helper:
    """One helper process and its JSON-line protocol."""

    def __init__(self, label: str, env: dict[str, str], cwd: str | None,
                 on_event: Callable[[dict], None], command: list[str] | None = None):
        self.label = label
        self._on_event = on_event
        args = command or [sys.executable, "-m", "r7s.backend.carla_host"]
        if (setpriv := shutil.which("setpriv")) is not None:
            # Die with r7sd even if it's SIGKILLed (stdin EOF also does it).
            args = [setpriv, "--pdeathsig", "KILL", "--", *args]
        self._write = threading.Lock()  # one writer at a time
        self._request = threading.Lock()  # one request/reply pair at a time
        self._replies: queue.Queue = queue.Queue()
        self._ready: queue.Queue = queue.Queue()
        self.tail: collections.deque[str] = collections.deque(maxlen=200)
        try:
            self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, text=True, bufsize=1, env=env, cwd=cwd)
        except OSError as e:
            raise BackendError(f"cannot start the Carla helper: {e}") from e
        threading.Thread(target=self._read_stdout, name=f"carla-out-{label}", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"carla-err-{label}", daemon=True).start()
        try:
            first = self._ready.get(timeout=START_TIMEOUT)
        except queue.Empty:
            self.kill()
            raise BackendError(f"the Carla helper didn't start within {START_TIMEOUT:g}s") from None
        if first.get("event") != "ready":
            self.proc.wait(timeout=5)
            raise BackendError(first.get("message") or "the Carla helper exited at startup")
        log.info("carla helper %s started (pid %s, %s Hz)", label, self.proc.pid, first.get("sampleRate"))

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            try:
                msg = json.loads(line)
            except ValueError:
                if line:
                    self.tail.append(line)
                continue
            if "reply" in msg:
                self._replies.put(msg)
            elif msg.get("event") in ("ready", "fatal"):
                if msg.get("event") == "fatal":
                    self.tail.append(msg.get("message", ""))
                self._ready.put(msg)
            else:
                self._on_event(msg)
        self._ready.put({"event": "fatal", "message": self._exit_message()})
        self._replies.put({"reply": "error", "message": self._exit_message()})

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            if line.strip():
                self.tail.append(line.rstrip("\n"))

    def _exit_message(self) -> str:
        last = next((t for t in reversed(self.tail) if t.strip()), "")
        return "the Carla helper exited" + (f": {last}" if last else "")

    @property
    def pid(self) -> int:
        return self.proc.pid

    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, obj: dict) -> None:
        with self._write:
            if self.proc.stdin is None or not self.alive():
                raise BackendError(self._exit_message())
            try:
                self.proc.stdin.write(json.dumps(obj) + "\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, ValueError, OSError) as e:
                raise BackendError(f"Carla helper: {e}") from e

    def request(self, obj: dict, timeout: float = REPLY_TIMEOUT) -> dict:
        with self._request:
            self.send(obj)
            try:
                reply = self._replies.get(timeout=timeout)
            except queue.Empty:
                raise BackendError(f"the Carla helper didn't answer {obj.get('op')} within {timeout:g}s") from None
        if reply.get("reply") != "ok":
            raise BackendError(reply.get("message") or f"{obj.get('op')} failed")
        return reply

    def quit(self, timeout: float = 3.0) -> None:
        if self.alive():
            try:
                self.send({"op": "quit"})
                self.proc.wait(timeout=timeout)
            except (BackendError, subprocess.TimeoutExpired):
                pass
        self.kill()

    def kill(self) -> None:
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass


class CarlaInstance:
    def __init__(self, backend: CarlaBackend, helper: Helper, spec: InstanceSpec, shared: bool):
        self.backend = backend
        self.helper = helper
        self.spec = spec
        self.shared = shared  # in a helper with other plugins: they live and die together
        self.has_window = False
        self.window = False  # the window's actual state, from the helper's events
        self._requested = False  # what r7s last asked for
        self._removed = False
        self.death: str | None = None  # why it died while its helper lives on (a dead bridge)
        self._events: list[dict] = []
        self._lock = threading.Lock()

    # called on a helper reader thread
    def on_event(self, msg: dict) -> None:
        with self._lock:
            if msg.get("event") == "window":
                self.window = bool(msg.get("open"))
                if msg.get("crashed"):
                    self._events.append({"kind": "window", "open": False, "by": "crash"})
                elif self.window != self._requested:
                    self._events.append({"kind": "window", "open": self.window, "by": "user"})
                    self._requested = self.window
            elif msg.get("event") == "error":
                self._events.append({"kind": "error", "message": msg.get("message", "")})
            elif msg.get("event") == "died":
                self.death = msg.get("message") or "it stopped"
                self.window = self._requested = False
        if msg.get("event") == "died" and self.backend.on_change is not None:
            self.backend.on_change()  # wake the reconciler

    def take_events(self) -> list[dict]:
        with self._lock:
            out, self._events = self._events, []
        return out

    @property
    def pid(self) -> int | None:
        return self.helper.pid

    def alive(self) -> bool:
        return not self._removed and self.death is None and self.helper.alive()

    def exit_code(self) -> int | None:
        return self.helper.proc.poll()

    def reap(self) -> None:
        """After a death the helper outlived (a dead bridge): unload the
        plugin, or end its own helper, so the restart can have its JACK
        client name back."""
        if self.death is None or self._removed:
            return
        if self.shared and self.helper.alive():
            try:
                self.helper.request({"op": "remove", "id": self.spec.id}, timeout=5.0)
            except BackendError as e:
                log.warning("removing dead %s from Carla: %s", self.spec.client, e)
        elif not self.shared:
            self.helper.quit(2.0)
        self.backend.forget(self)
        self._removed = True

    def set_param(self, symbol: str, value: float) -> None:
        if not self.alive():
            raise BackendError(f"{self.spec.client} is not running")
        self.helper.send({"op": "set", "id": self.spec.id, "symbol": symbol, "value": value})

    def set_window(self, open_: bool) -> None:
        if not self.has_window:
            raise BackendError(f"{self.spec.client} has no native window")
        with self._lock:
            self._requested = open_
        self.helper.request({"op": "window", "id": self.spec.id, "open": open_})
        with self._lock:
            self.window = open_

    def get_state(self) -> dict:
        """The helper's getState reply: "chunk" (Carla's state, base64;
        vstpreset/fxp.from_carla read it), "params" and "program"."""
        reply = self.helper.request({"op": "getState", "id": self.spec.id})
        return {k: reply.get(k) for k in ("chunk", "params", "program", "programIndex")}

    def stop(self, timeout: float = 2.0) -> None:
        if self.shared:
            if self.alive():
                try:
                    self.helper.request({"op": "remove", "id": self.spec.id}, timeout=timeout + 3)
                except BackendError as e:
                    log.warning("removing %s from Carla: %s", self.spec.client, e)
            self.backend.forget(self)
        else:
            self.helper.quit(timeout)
            self.backend.forget(self)
        self._removed = True
        log.info("stopped %s", self.spec.client)

    def output_tail(self, n: int = 20) -> list[str]:
        return list(self.helper.tail)[-n:]


class CarlaBackend:
    name = "carla"

    def __init__(self, host: str, process: str, plugin_paths: list[str], bundles: list[str] | None = None,
                 work_dir: Path | None = None, display: str = "auto",
                 env: dict[str, str] | None = None, command: list[str] | None = None):
        self.host = host
        self.process = process
        self.plugin_paths = [os.path.expanduser(p) for p in plugin_paths]
        self.bundle_dirs = sorted({str(Path(b).parent) for b in bundles or []})
        self.work_dir = work_dir
        self.display = display
        self.env = dict(os.environ if env is None else env)
        self.command = command  # tests: a fake helper
        self.on_change: Callable[[], None] | None = None  # set by the reconciler: wakes it
        self._shared: Helper | None = None
        self._instances: dict[str, CarlaInstance] = {}
        self._lock = threading.Lock()
        if work_dir is not None:
            work_dir.mkdir(parents=True, exist_ok=True)

    # --- environment -----------------------------------------------------

    def problems(self) -> list[str]:
        out = []
        if self.command is None:
            if not LIBRARY.is_file():
                out.append(f"Carla's engine library {LIBRARY} not found; {INSTALL_HINT}")
            if not BINDINGS.is_file():
                out.append(f"Carla's Python bindings {BINDINGS} not found; {INSTALL_HINT}")
        if self.display == "always" and not display_available(self.env):
            out.append("display: always, but r7sd can't reach a graphical session ($DISPLAY/$WAYLAND_DISPLAY)")
        return out

    def info(self) -> dict:
        return {"backend": self.name, "path": str(LIBRARY) if LIBRARY.is_file() else None,
                "version": None, "process": self.process,
                "helpers": sorted({*([self._shared.pid] if self._shared and self._shared.alive() else []),
                                   *(i.pid for i in self._instances.values() if not i.shared and i.alive())})}

    def can_show_windows(self) -> bool:
        return self.display != "never" and display_available(self.env)

    # --- instances -------------------------------------------------------

    def _helper_env(self, spec: InstanceSpec | None) -> dict[str, str]:
        env = dict(self.env)
        paths = list(self.bundle_dirs)
        if spec is not None and spec.bundle:
            paths.insert(0, str(Path(spec.bundle).parent))
        env["LV2_PATH"] = ":".join(dict.fromkeys([*paths, *self.plugin_paths]))
        env["R7S_CARLA_LIB"] = str(LIB_DIR)
        env["R7S_CARLA_BINDINGS"] = str(BINDINGS_DIR)
        # One name per helper: PipeWire renames a second client of the same name
        # (`r7s-host-carla.121`), and the plugin clients in that process then get
        # its name as a prefix (`r7s-host-carla.121/r7s-ferric`), not `r7s-ferric`.
        env["R7S_CARLA_CLIENT"] = f"r7s-host-{self.host}" + (f"-{spec.id}" if spec is not None else "")
        return env

    def _dispatch(self, msg: dict) -> None:
        inst = self._instances.get(msg.get("id", ""))
        if inst is not None:
            inst.on_event(msg)
        elif msg.get("event") == "error":
            log.warning("carla helper (%s): %s", self.host, msg.get("message"))
        if self.on_change is not None:
            self.on_change()

    def _shared_helper(self) -> Helper:
        if self._shared is None or not self._shared.alive():
            if self._shared is not None:
                self._shared.kill()
            cwd = str(self.work_dir) if self.work_dir else None
            self._shared = Helper(self.host, self._helper_env(None), cwd, self._dispatch, self.command)
        return self._shared

    def start(self, spec: InstanceSpec, params: dict[str, float]) -> CarlaInstance:
        if self.command is None and not LIBRARY.is_file():
            raise BackendError(f"Carla isn't installed; {INSTALL_HINT}")
        shared = self.process == "shared" and spec.platform == "native"
        if shared:
            helper = self._shared_helper()
        else:
            cwd = None
            if self.work_dir is not None:
                d = self.work_dir / "plugins" / spec.id
                d.mkdir(parents=True, exist_ok=True)
                cwd = str(d)
            helper = Helper(f"{self.host}/{spec.id}", self._helper_env(spec), cwd, self._dispatch, self.command)
        inst = CarlaInstance(self, helper, spec, shared)
        self._instances[spec.id] = inst
        try:
            reply = helper.request({"op": "add", "id": spec.id, "client": spec.client, "uri": spec.uri,
                                    "format": spec.format, "platform": spec.platform,
                                    "params": params, "program": spec.preset_label,
                                    "state": spec.preset_path if spec.format in ("vst3", "vst2") else None})
        except BackendError:
            self._instances.pop(spec.id, None)
            if not shared:
                helper.quit()
            raise
        inst.has_window = bool(reply.get("hasWindow"))
        log.info("started %s in carla (helper pid %s): %s", spec.client, helper.pid, spec.uri)
        return inst

    def forget(self, inst: CarlaInstance) -> None:
        if self._instances.get(inst.spec.id) is inst:
            del self._instances[inst.spec.id]

    def close(self) -> None:
        """Stop the shared helper (its plugins were stopped first)."""
        if self._shared is not None:
            self._shared.quit()
            self._shared = None
