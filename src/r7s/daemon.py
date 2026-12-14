"""r7sd: the reconciler daemon, serving the r7s API on a Unix socket."""

from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import shutil
import signal
import socket
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__
from .api import Api, dumps
from .backend.base import Backend, BackendError
from .app_midi import AppMidi
from .backend.app import AppBackend
from .backend.carla import CarlaBackend
from .client import default_socket
from .backend.jalv import JalvBackend, clear_work_tree
from .config import resolve_plugin_paths
from .hw import inventory
from .jackgraph import JackGraph
from .loader import LoadResult
from .eventlog import EventLog, choose_sink
from .midi_cc import CcRouter
from .schema import PluginHostSpec, UiSpec
from .hw.uevent import UeventMonitor
from .ui.server import ParamFeed, UiServer, display_value
from .lv2.world import PluginWorld
from .reconciler import Reconciler
from .store import Store, default_state_dir
from .validate import rig_bundles

log = logging.getLogger("r7sd")


# --- HTTP over a Unix socket ------------------------------------------------


class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def make_handler(api: Api):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"r7sd/{__version__}"

        def address_string(self) -> str:
            return "unix"

        def log_message(self, fmt, *args) -> None:
            log.debug("api: " + fmt, *args)

        def _send(self, code: int, payload) -> None:
            body = dumps(payload)
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            return json.loads(self.rfile.read(n))

        def _route(self, method: str) -> None:
            url = urlparse(self.path)
            q = {k: v[-1] for k, v in parse_qs(url.query).items()}
            parts = [p for p in url.path.split("/") if p]
            try:
                if parts[:1] != ["v1"]:
                    return self._send(404, {"error": "not found"})
                parts = parts[1:]
                if method == "GET" and parts == ["status"]:
                    return self._send(*api.status())
                if method == "GET" and parts == ["events"]:
                    return self._send(*api.events(float(q.get("since", 0))))
                if method == "GET" and parts == ["resources"]:
                    return self._send(*api.list(q.get("kind")))
                if method == "GET" and len(parts) == 3 and parts[0] == "resources":
                    return self._send(*api.get(parts[1], parts[2]))
                if method == "POST" and parts == ["apply"]:
                    return self._send(*api.apply(self._body()))
                if method == "POST" and parts == ["diff"]:
                    return self._send(*api.diff(self._body()))
                if method == "POST" and parts == ["delete"]:
                    b = self._body()
                    return self._send(*api.delete(b.get("refs") or [], bool(b.get("dryRun"))))
                if method == "POST" and len(parts) == 3 and parts[0] == "plugins" and parts[2] == "preset":
                    return self._send(*api.save_preset(parts[1], self._body()))
                if method == "POST" and len(parts) == 3 and parts[0] == "plugins" and parts[2] == "window":
                    return self._send(*api.window(parts[1], self._body()))
                if method == "GET" and len(parts) == 2 and parts[0] == "snapshot":
                    return self._send(*api.snapshot(parts[1]))
                return self._send(404, {"error": f"no route for {method} {url.path}"})
            except (ValueError, KeyError) as e:
                return self._send(400, {"error": f"bad request: {e}"})
            except Exception as e:  # report, don't kill the server thread silently
                log.exception("API error")
                return self._send(500, {"error": str(e)})

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

    return Handler


def _claim_socket(path: str) -> None:
    """Remove a stale socket; refuse if another r7sd answers on it."""
    if not os.path.exists(path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        return
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(path)
    except OSError as e:
        if e.errno in (errno.ECONNREFUSED, errno.ENOENT):
            os.unlink(path)
            return
        raise
    finally:
        s.close()
    raise SystemExit(f"r7sd: another r7sd is already listening on {path}")


# --- wiring -------------------------------------------------------------------


def _config(res: LoadResult):
    cs = res.of_kind("Config")
    return cs[0].resource.spec if cs else None


def make_world(res: LoadResult) -> PluginWorld:
    paths = resolve_plugin_paths((), res).paths
    return PluginWorld.load(paths, extra_bundles=rig_bundles(res))


def make_backend(name: str, spec: PluginHostSpec, res: LoadResult, state_dir: Path | None = None) -> Backend:
    """The backend for one PluginHost. Each host gets its own work dir, so a
    host starting up never clears files under another host's plugins."""
    if spec.driver == "app":
        return AppBackend(state_dir / "apps" if state_dir is not None else None)
    work_dir = state_dir / "hosts" / name if state_dir is not None else None
    paths = resolve_plugin_paths((), res).paths
    if spec.driver == "jalv":
        return JalvBackend(paths, spec.settings.path, work_dir)
    if spec.driver == "carla":
        return CarlaBackend(name, spec.settings.process, paths, [str(b) for b in rig_bundles(res)],
                            work_dir, spec.display.value)
    raise BackendError(f"the {spec.driver} driver isn't implemented yet")


def backend_key(name: str, spec: PluginHostSpec, res: LoadResult):
    """What restarts a host's plugins when it changes. `display` isn't in it:
    the reconciler applies it live (it only opens and closes windows)."""
    key = [spec.model_dump_json(exclude={"display"}), tuple(resolve_plugin_paths((), res).paths)]
    if spec.driver == "carla":
        key.append(tuple(str(b) for b in rig_bundles(res)))  # a shared helper's LV2_PATH
    return tuple(key)


def _stderr_is_journal() -> bool:
    """systemd sets JOURNAL_STREAM=dev:ino when stderr goes to the journal."""
    js = os.environ.get("JOURNAL_STREAM", "")
    try:
        dev, ino = (int(x) for x in js.split(":"))
        st = os.fstat(2)
    except (ValueError, OSError):
        return False
    return (st.st_dev, st.st_ino) == (dev, ino)


def _stderr_echo(sink):
    """Echo events to stderr for terminals; skip it when stderr *is* the
    journal and events already go there with structured fields."""
    if sink.name == "journal" and _stderr_is_journal():
        return None
    elog = logging.getLogger("r7s.events")

    def echo(r) -> None:
        level = logging.WARNING if r.priority <= 4 else logging.DEBUG if r.priority == 7 else logging.INFO
        elog.log(level, "%s %s %s: %s", r.type, r.reason, r.object, r.message)

    return echo


def maybe_reexec_under_pw_jack(argv: list[str]) -> None:
    """Make sure libjack is PipeWire's when PipeWire is running."""
    if os.environ.get("R7S_NO_REEXEC") or "pipewire-0.3/jack" in os.environ.get("LD_LIBRARY_PATH", ""):
        return
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not runtime or not os.path.exists(os.path.join(runtime, "pipewire-0")):
        return  # no PipeWire: use whatever libjack (jackd) is installed
    pw_jack = shutil.which("pw-jack")
    if pw_jack is None:
        return
    os.environ["R7S_NO_REEXEC"] = "1"
    os.execv(pw_jack, [pw_jack, sys.executable, "-m", "r7s.daemon", *argv])


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="r7sd", description="Ravenetes reconciler daemon")
    ap.add_argument("--socket", default=default_socket(), help="API socket path")
    ap.add_argument("--state-dir", type=Path, default=default_state_dir())
    ap.add_argument("--log-level", default=os.environ.get("R7S_LOG_LEVEL", "info"))
    ap.add_argument("--version", action="version", version=f"r7sd {__version__}")
    args = ap.parse_args(argv)
    maybe_reexec_under_pw_jack(argv)

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    store = Store(args.state_dir)
    for problem in store.load():
        log.warning("%s", problem)

    cfg = _config(store.as_load_result())
    make_sink = lambda backend: choose_sink(backend, args.state_dir)  # noqa: E731
    sink = make_sink(cfg.log.backend if cfg else "auto")
    events = EventLog([sink], echo=_stderr_echo(sink))
    log.info("event log: %s%s", sink.name, f" ({sink.path})" if sink.name == "file" else "")

    # Before per-host work dirs, every jalv ran under <state>/jalv.
    if (legacy := args.state_dir / "jalv").is_dir():
        clear_work_tree(legacy)
    reconciler = Reconciler(
        store,
        make_backend=lambda name, spec, res: make_backend(name, spec, res, args.state_dir),
        make_graph=lambda cb: JackGraph("r7sd", on_change=cb),
        make_world=make_world,
        hw_snapshot=inventory.snapshot,
        backend_key=backend_key,
        make_cc_router=lambda sink: CcRouter(sink),
        eventlog=events,
        make_sink=make_sink,
        app_midi=AppMidi(),
    )
    api = Api(store, reconciler, make_world, inventory.snapshot, args.socket)
    ui = UiServer(reconciler, store, lambda: api.status()[1])
    api.ui = ui
    reconciler.log.listeners.append(lambda r: ui.broadcaster.publish("event", r.to_dict()))
    reconciler.status_listeners.append(
        lambda st: ui.broadcaster.publish("status", {"revision": st.get("revision"), "passes": st.get("passes")}))
    params_feed = ParamFeed(ui.broadcaster, display_value(reconciler))
    reconciler.param_listeners.append(params_feed.push)
    params_feed.start()
    ui_error = [None]

    def ui_hook(res: LoadResult) -> None:
        cfg = _config(res)
        spec = cfg.ui if cfg else UiSpec()
        msg = ui.ensure(spec.enabled, spec.listen)
        if msg:
            reconciler.event("system", "UiListening", "ui", msg)
        if ui.error != ui_error[0]:
            ui_error[0] = ui.error
            if ui.error:
                reconciler.event("system", "UiUnavailable", "ui", ui.error)

    reconciler.pass_hooks.append(ui_hook)
    hotplug = UeventMonitor(lambda ev: reconciler.hardware_changed(f"{ev.action} {ev.card} ({ev.devpath})"))
    hotplug.start()

    _claim_socket(args.socket)
    old_umask = os.umask(0o177)  # socket is private to this user
    try:
        server = UnixHTTPServer(args.socket, make_handler(api))
    finally:
        os.umask(old_umask)

    stopping = threading.Event()

    def on_signal(signum, frame):
        if not stopping.is_set():
            stopping.set()
            log.info("received %s; shutting down", signal.Signals(signum).name)
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    reconciler.event("system", "Started", "r7sd", f"r7sd {__version__} listening on {args.socket}")
    reconciler.start()
    reconciler.poke()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        reconciler.event("system", "Stopping", "r7sd", "shutting down")
        params_feed.stop()
        ui.stop()
        hotplug.stop()
        reconciler.shutdown()
        server.server_close()
        reconciler.event("system", "Stopped", "r7sd", "stopped")
        events.close()
        try:
            os.unlink(args.socket)
        except FileNotFoundError:
            pass
        log.info("stopped")


if __name__ == "__main__":
    main()
