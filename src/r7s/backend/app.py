"""The app runner: standalone programs (App resources) as rig members.

Not a plugin host: each instance is the program itself, started with its
audio named for JACK (PIPEWIRE_ALSA) and stopped gracefully, by closing its
windows before any signal (docs/DESIGN.md, App).
"""

from __future__ import annotations

import collections
import logging
import os
import shutil
import signal
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from ..apps import expand
from . import x11
from .base import BackendError, InstanceSpec
from .carla import display_available

log = logging.getLogger(__name__)
TERM_GRACE = 2.0  # after SIGTERM, before SIGKILL


def pipewire_alsa_props(client: str) -> str:
    """PipeWire's ALSA plugin reads its stream properties from PIPEWIRE_ALSA:
    the JACK client name r7s wires, and no automatic link to the speakers."""
    return (f'{{ node.name = "{client}" node.description = "{client}" application.name = "{client}" '
            "node.autoconnect = false }")


def app_env(base: dict[str, str], extra: dict[str, str], client: str) -> dict[str, str]:
    """The environment an app starts with. r7sd runs under pw-jack (so its
    own libjack is PipeWire's); an app inheriting that would find a JACK
    server, and JUCE programs such as Helm prefer JACK to ALSA, under a name
    and ports r7s doesn't choose. Apps declare `audio: via: alsa`, so they
    get the library path r7sd started with."""
    env = dict(base)
    env.pop("R7S_NO_REEXEC", None)
    kept = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p and "pipewire-0.3/jack" not in p]
    if kept:
        env["LD_LIBRARY_PATH"] = ":".join(kept)
    else:
        env.pop("LD_LIBRARY_PATH", None)
    env.update(extra)
    env["PIPEWIRE_ALSA"] = pipewire_alsa_props(client)
    return env


class WindowOps:
    """Finding, hiding and showing a program's windows (X11); tests replace it."""

    def __init__(self, display: str | None):
        self.display = display

    def find(self, pid: int) -> list[int]:
        return x11.find_windows(pid, self.display)

    def set_visible(self, windows: list[int], visible: bool) -> bool:
        return x11.set_visible(windows, visible, self.display)


class AppInstance:
    """One running program."""

    shared = False
    # Its window is the program: exiting with 0 is the user closing it, not
    # a crash (the reconciler checks this).
    exit_zero_is_close = True

    def __init__(self, spec: InstanceSpec, proc: subprocess.Popen, closer: Callable[[int], int],
                 windows: WindowOps | None = None):
        self.spec = spec
        self.proc = proc
        self._closer = closer
        self._windows = windows
        self._hidden: list[int] = []  # windows r7s hid (the tray): the program keeps running
        self._stopping = False
        self.tail: collections.deque[str] = collections.deque(maxlen=200)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                threading.Thread(target=self._read, args=(stream,), name=f"app-{spec.id}", daemon=True).start()

    def _read(self, stream) -> None:
        for line in stream:
            if line.strip():
                self.tail.append(line.rstrip("\n"))

    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def window(self) -> bool:
        return self.alive() and not self._hidden

    def hide(self) -> bool:
        """Hide its windows; it keeps playing. False if it has none r7s can
        find (no X11, or not yet mapped)."""
        if self._windows is None or not self.alive():
            return False
        found = self._windows.find(self.proc.pid)
        if not found or not self._windows.set_visible(found, False):
            return False
        self._hidden = found
        return True

    def show(self) -> bool:
        if self._windows is None or not self._hidden:
            return False
        if not self._windows.set_visible(self._hidden, True):
            return False
        self._hidden = []
        return True

    def alive(self) -> bool:
        return self.proc.poll() is None

    def exit_code(self) -> int | None:
        return self.proc.poll()

    @property
    def stopped_by_r7s(self) -> bool:
        return self._stopping

    def set_param(self, symbol: str, value: float) -> None:
        raise BackendError(f"{self.spec.id} is an app; it has no parameters (control it over MIDI)")

    def stop(self, timeout: float | None = None) -> None:
        """Close its windows (so it can save), then SIGTERM, then SIGKILL."""
        self._stopping = True
        if not self.alive():
            return
        wait = self.spec.stop_timeout if timeout is None else timeout
        asked = self._closer(self.proc.pid)
        if asked:
            try:
                self.proc.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                log.warning("%s didn't close within %gs of closing its window; sending SIGTERM", self.spec.id, wait)
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(timeout=TERM_GRACE)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def output_tail(self, n: int = 20) -> list[str]:
        return list(self.tail)[-n:]


class AppBackend:
    name = "app"

    def __init__(self, work_dir: Path | None = None, env: dict[str, str] | None = None,
                 closer: Callable[[int], int] | None = None, windows: WindowOps | None = None):
        self.work_dir = work_dir
        self.env = dict(os.environ if env is None else env)
        self._closer = closer or (lambda pid: x11.close_windows(pid, self.env.get("DISPLAY")))
        self._windows = windows or WindowOps(self.env.get("DISPLAY"))

    def problems(self) -> list[str]:
        return [] if display_available(self.env) else [
            "no graphical session ($DISPLAY/$WAYLAND_DISPLAY): apps with windows may not start"]

    def info(self) -> dict:
        return {"driver": "app"}

    def can_show_windows(self) -> bool:
        return display_available(self.env)

    def state_dir(self, plugin_id: str) -> Path | None:
        if self.work_dir is None:
            return None
        d = self.work_dir / plugin_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def start(self, spec: InstanceSpec, params: dict[str, float]) -> AppInstance:
        state = self.state_dir(spec.id)
        args = expand(spec.command, spec.id, state)
        env = app_env(self.env, dict(spec.env), spec.client)
        if (setpriv := shutil.which("setpriv")) is not None:
            args = [setpriv, "--pdeathsig", "TERM", "--", *args]  # setpriv execs: the pid is the program's
        try:
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, bufsize=1, env=env, cwd=str(state) if state else None,
                                    start_new_session=True)
        except OSError as e:
            raise BackendError(f"can't start {spec.command[0]}: {e.strerror or e}") from e
        log.info("started app %s (pid %s): %s", spec.id, proc.pid, " ".join(args))
        return AppInstance(spec, proc, self._closer, self._windows)

    def close(self) -> None:
        pass
