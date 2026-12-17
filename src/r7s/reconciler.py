"""The reconcile loop: make the running plugins and JACK edges match the store.

One thread owns every side effect (processes, JACK connections). Anything
else (API requests, JACK callbacks) only calls `poke()`.

Policy (docs/DESIGN.md):
- Structure is reconciled continuously: crashed plugins restart with backoff,
  r7s-declared edges removed by someone else come back.
- Parameters are sent when the desired value changes (apply, rig switch).
  `applied` is what the spec last asked for; `live` is what any source
  (spec or MIDI CC) last sent. Only spec changes are compared against
  `applied`, so CC moves and native-UI tweaks persist until the spec changes.
- r7s only removes edges it created.
- One backend per PluginHost. Changing a host's settings restarts only the
  plugins on that host.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .backend.base import Backend, BackendError, Instance, InstanceSpec
from .desired import Desired, cc_routes, compute_desired
from .hosts import DRIVERS, host_specs
from .hw.inventory import Hardware
from .hw.pipewire import PipeWireError
from .jackgraph import Edge, Graph, GraphError
from .loader import LoadResult
from .lv2.world import PluginWorld
from .eventlog import EventLog
from .schema import BUILTIN_HOST, PluginHostSpec
from .store import Store

log = logging.getLogger(__name__)

BACKOFF_START = 1.0
BACKOFF_MAX = 30.0
HW_REFRESH = 10.0
XRUN_CHANGE_WINDOW = 1.5  # seconds after a structural change
HOTPLUG_FOLLOWUPS = (0.5, 2.0, 5.0)  # re-read hardware this long after a uevent  # seconds; also refreshed on any JACK graph change
EPS = 1e-9


@dataclass
class Managed:
    spec: InstanceSpec
    instance: Instance
    applied: dict[str, float]  # last values enforced from the spec
    live: dict[str, float]  # last values sent from any source
    started_at: float
    window: bool = False  # window state r7s last enforced (a user's close doesn't change it)


@dataclass
class AppIntent:
    """Whether an app should be running (docs/DESIGN.md, App). Starts as the
    spec's `ui`; the user closing its window, or the tray, changes it; a
    change to the App or `ui` resets it."""

    spec: InstanceSpec
    ui: bool
    running: bool


@dataclass
class WindowRequest:
    """A request about a running plugin from the API (tray, r7sctl): open or
    close its window, or (kind "state") fetch its state for a preset.
    Served on the reconciler thread; the caller waits on `done`."""

    plugin: str
    open: bool | None
    source: str
    kind: str = "window"
    done: threading.Event = field(default_factory=threading.Event)
    result: tuple[int, dict] = (500, {"error": "not served"})


@dataclass
class CrashRecord:
    restarts: int = 0
    next_attempt: float = 0.0
    backoff: float = BACKOFF_START
    last_exit: int | None = None
    last_error: str | None = None
    tail: list[str] = field(default_factory=list)


class Reconciler:
    def __init__(
        self,
        store: Store,
        make_backend: Callable[[str, PluginHostSpec, LoadResult], Backend],
        make_graph: Callable[[Callable[[], None]], Graph],
        make_world: Callable[[LoadResult], PluginWorld],
        hw_snapshot: Callable[[], Hardware],
        clock: Callable[[], float] = time.monotonic,
        # What counts as a change to a host: a new key rebuilds its backend.
        # `display` is left out: it's applied live.
        backend_key: Callable[[str, PluginHostSpec, LoadResult], object] = (
            lambda name, spec, res: spec.model_dump_json(exclude={"display"})),
        make_cc_router: Callable[[Callable[[str, str, float], None]], object] | None = None,
        eventlog: EventLog | None = None,
        make_sink: Callable[[str], object] | None = None,
        app_midi=None,
    ):
        self.store = store
        self._make_backend = make_backend
        self._make_graph = make_graph
        self._make_world = make_world
        self._backend_key = backend_key
        self._hw_snapshot = hw_snapshot
        self.clock = clock

        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lock = threading.RLock()  # guards status/events for readers

        self.graph: Graph | None = None
        self.graph_error: str | None = None
        self.backends: dict[str, Backend] = {}  # PluginHost name -> its backend
        self._host_keys: dict[str, object] = {}
        self._host_specs: dict[str, PluginHostSpec] = {}
        self._host_errors: dict[str, str] = {}  # hosts whose backend couldn't be made
        self._stored_hosts: set[str] = set()
        self._no_display: set[str] = set()  # hosts already told there's no graphical session
        self._window_requests: list[WindowRequest] = []
        self.app_midi = app_midi  # AppMidi: MIDI into apps over the sequencer
        self.app_intent: dict[str, AppIntent] = {}
        self.app_midi_status: dict[str, tuple[set, str | None]] = {}
        self.app_presets: dict[str, dict] = {}  # app id -> {name, state, reason, key}
        self._preset_due: float | None = None  # when a waiting app preset is next due
        self.device_presets: dict[str, dict] = {}  # Device -> {preset, state, reason, key, seen}
        self.world: PluginWorld | None = None
        self._world_rev = -1
        self.hw: Hardware | None = None
        self.hw_error: str | None = None
        self._hw_at = -1e9
        self._hw_dirty = True
        self._hw_followups: list[float] = []

        self.managed: dict[str, Managed] = {}
        self.crashes: dict[str, CrashRecord] = {}
        self.owned: set[Edge] = set()
        self.desired: Desired | None = None
        self.status: dict = {}
        self.log = eventlog or EventLog()
        self.log._rig = lambda: self.desired.rig if self.desired else None
        self.passes = 0
        self.xruns_total = 0
        self.rig_xruns: dict[str, int] = {}
        self.cpu_load: float | None = None
        self._sample_rate: int | None = None
        self._device_present: dict[str, bool] = {}
        self._last_rig: str | None = None
        self._last_change = -1e9  # clock() of the last plugin start/stop or re-cable
        self.pass_hooks: list[Callable[[LoadResult], None]] = []  # run each pass, on this thread
        self.status_listeners: list[Callable[[dict], None]] = []  # after each status publish
        # (plugin, symbol, value) for every parameter value r7s sends, from
        # the spec or a MIDI CC. Called on the sending thread: keep it cheap.
        self.param_listeners: list[Callable[[str, str, float], None]] = []
        self.log_cc_values = False  # Config spec.log.midiCC
        self._make_sink = make_sink
        self._log_backend: str | None = None
        self.cc_router = make_cc_router(self.apply_cc) if make_cc_router else None
        self.cc_problems: list[str] = []
        self.reconciled_revision = -1  # store revision the last finished pass saw

    # --- events ------------------------------------------------------------

    @property
    def events(self):
        """Recent events, newest last (consecutive duplicates folded)."""
        return self.log.recent

    def event(self, type_: str, reason: str, obj: str, message: str, **fields) -> None:
        self.log.emit(type_, reason, obj, message, **fields)

    # --- loop --------------------------------------------------------------

    def poke(self) -> None:
        self._wake.set()

    def _graph_changed(self) -> None:
        self._hw_dirty = True
        self._wake.set()

    def start(self) -> None:
        if self.cc_router is not None:
            self.cc_router.start()
        self._thread = threading.Thread(target=self._run, name="reconciler", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._wake.wait(timeout=self._next_wait())
                self._wake.clear()
                if self._stop.is_set():
                    break
                try:
                    self.reconcile_once()
                except Exception as e:  # never let the loop die
                    log.exception("reconcile failed")
                    self.event("reconciler", "Error", "r7sd", f"reconcile failed: {e}")
        finally:
            # Must happen on this thread: plugins are started with a
            # parent-death signal tied to the thread that spawned them, so
            # they are SIGKILLed the moment this thread exits.
            self._stop_all("daemon shutting down")

    def _stop_all(self, why: str) -> None:
        for pid in list(self.managed):
            self._stop_instance(pid, why)
        for name in list(self.backends):
            self._close_backend(name)

    def _close_backend(self, name: str) -> None:
        """Stop a backend's own processes (a shared Carla helper)."""
        backend = self.backends.pop(name, None)
        close = getattr(backend, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                log.exception("closing host %s", name)

    def shutdown(self) -> None:
        if self.cc_router is not None:
            self.cc_router.stop()
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=15)
        else:
            self._stop_all("daemon shutting down")
        if self.app_midi is not None:
            self.app_midi.close()
        if self.graph:
            self.graph.close()

    # --- one pass ----------------------------------------------------------

    def _ensure_graph(self) -> bool:
        if self.graph is not None and self.graph.alive():
            return True
        if self.graph is not None:
            self.event("system", "JackLost", "jack", "lost the JACK server; reconnecting")
            self.graph = None
            self.owned.clear()
        try:
            self.graph = self._make_graph(self._graph_changed)
            if self.graph_error:
                self.event("system", "JackConnected", "jack", "connected to JACK")
            self.graph_error = None
            return True
        except GraphError as e:
            if self.graph_error != str(e):
                self.event("system", "JackUnavailable", "jack", str(e))
            self.graph_error = str(e)
            return False

    def hardware_changed(self, what: str) -> None:
        """A hotplug event. Hardware is re-read now and a few more times as
        udev and PipeWire catch up (permissions, nodes, bridge ports)."""
        now = self.clock()
        with self.lock:
            self._hw_dirty = True
            self._hw_followups = sorted({*self._hw_followups, *(now + d for d in HOTPLUG_FOLLOWUPS)})
        self.event("device", "Hotplug", "hardware", what)
        self._wake.set()

    def _next_wait(self) -> float:
        with self.lock:
            due = [t for t in (self._hw_followups[:1] + [self._preset_due]) if t is not None]
            if not due:
                return 2.0
            return max(0.0, min(2.0, min(due) - self.clock()))

    def _refresh_hw(self, now: float) -> None:
        with self.lock:
            due = [t for t in self._hw_followups if t <= now]
            if due:
                self._hw_followups = [t for t in self._hw_followups if t > now]
                self._hw_dirty = True
        if not self._hw_dirty and now - self._hw_at < HW_REFRESH:
            return
        self._hw_dirty = False
        self._hw_at = now
        try:
            self.hw = self._hw_snapshot()
            self.hw_error = None
        except PipeWireError as e:
            self.hw = None
            self.hw_error = str(e)

    def reconcile_once(self) -> None:
        now = self.clock()
        self.passes += 1
        revision = self.store.revision
        resources = self.store.as_load_result()

        self._sync_hosts(resources)
        self._apply_log_config(resources)
        if self.world is None or self._world_rev != self.store.revision:
            self.world = self._make_world(resources)
            self._world_rev = self.store.revision

        if not self._ensure_graph():
            self._serve_window_requests(None)
            self._publish(resources, None, {}, set(), revision)
            return
        graph = self.graph
        self._refresh_hw(now)
        ports = graph.ports()
        gens = {s.name: s.generation for s in self.store.list("Rig")}
        desired = compute_desired(resources, self.world, self.hw, self.hw_error, set(ports), gens)
        self._note_rig_change(desired)
        self.desired = desired
        self._note_devices(desired)
        self._note_audio_engine(graph)

        # 1. notice instances that died on their own. Plugins sharing a
        # process (a shared Carla helper) die together: one HostCrashed event.
        shared_deaths: dict[tuple[str, int | None], list[str]] = {}
        for pid, m in list(self.managed.items()):
            if not m.instance.alive():
                rc = m.instance.exit_code()
                if rc == 0 and getattr(m.instance, "exit_zero_is_close", False):
                    # Its window is the program: the user closed it. Not a crash.
                    intent = self.app_intent.get(pid)
                    if intent is not None:
                        intent.running = False
                    del self.managed[pid]
                    self.crashes.pop(pid, None)
                    self._last_change = now
                    self.event("plugin", "WindowClosed", f"plugin/{pid}", "closed by the user (the app exited)",
                               by="user")
                    continue
                rec = self.crashes.setdefault(pid, CrashRecord())
                rec.restarts += 1
                rec.last_exit = rc
                rec.tail = m.instance.output_tail()
                rec.next_attempt = now + rec.backoff
                # died while its process lives on (a Carla bridge): say why, and
                # unload what's left so the restart can have its JACK client name
                death = getattr(m.instance, "death", None)
                if death is not None:
                    rec.last_error = death
                    try:
                        m.instance.reap()
                    except Exception as e:  # noqa: BLE001 - the restart reports what's wrong
                        log.warning("cleaning up after %s: %s", pid, e)
                if getattr(m.instance, "shared", False) and rc is not None and death is None:
                    shared_deaths.setdefault((m.spec.host, m.instance.pid), []).append(pid)
                else:
                    self.event("plugin", "Crashed", f"plugin/{pid}",
                               f"{death or f'exited with {rc}'}; restarting in {rec.backoff:g}s")
                rec.backoff = min(rec.backoff * 2, BACKOFF_MAX)
                # Keep edge ownership: JACK dropped the edges with the client,
                # and they're reported as "Restored" when it comes back.
                del self.managed[pid]
        for (host, proc), pids in shared_deaths.items():
            rc = self.crashes[pids[0]].last_exit
            self.event("host", "HostCrashed", f"host/{host}",
                       f"host process {proc} exited with {rc}, taking {', '.join(sorted(pids))} with it; restarting",
                       plugins=sorted(pids))

        # 2. stop what's no longer wanted, or wanted differently
        for pid, m in list(self.managed.items()):
            want = desired.plugins.get(pid)
            if want is None:
                self._stop_instance(pid, "removed from the active rig" if desired.rig else "no active rig")
            elif want.spec != m.spec:
                self._stop_instance(pid, "plugin definition changed; restarting")
        for pid in list(self.crashes):
            if pid not in desired.plugins:
                del self.crashes[pid]
        self._sync_app_intents(desired)

        # 3. start what's missing
        for pid, want in desired.plugins.items():
            if pid in self.managed:
                continue
            intent = self.app_intent.get(pid)
            if intent is not None and not intent.running:
                continue  # an app the user (or ui: false) closed
            rec = self.crashes.get(pid)
            if rec and now < rec.next_attempt:
                continue
            if want.spec.midi and self.app_midi is not None and (why := self.app_midi.ensure_port(pid)) is not None:
                self.event("midi", "AppMidiFailed", f"plugin/{pid}", why)
            try:
                backend = self.backends.get(want.spec.host)
                if backend is None:
                    why = self._host_errors.get(want.spec.host) or "no such PluginHost"
                    raise BackendError(f"host {want.spec.host!r} is unavailable: {why}")
                inst = backend.start(want.spec, want.launch_params())
            except BackendError as e:
                rec = self.crashes.setdefault(pid, CrashRecord())
                rec.last_error = str(e)
                rec.next_attempt = now + rec.backoff
                rec.backoff = min(rec.backoff * 2, BACKOFF_MAX)
                self.event("plugin", "StartFailed", f"plugin/{pid}", str(e))
                continue
            self.managed[pid] = Managed(want.spec, inst, dict(want.params), dict(want.params), now)
            self._last_change = now
            self.event("plugin", "Started", f"plugin/{pid}",
                       f"{want.spec.uri} on host {want.spec.host} (pid {inst.pid})")

        # 4. parameters
        for pid, m in self.managed.items():
            want = desired.plugins.get(pid)
            if want is None:
                continue
            for sym, val in want.params.items():
                if sym not in m.applied or abs(m.applied[sym] - val) > EPS:
                    try:
                        m.instance.set_param(sym, val)
                        m.applied[sym] = val
                        m.live[sym] = val
                        self.event("plugin", "ParameterSet", f"plugin/{pid}", f"{sym} = {val:g}")
                        self._notify_param(pid, sym, val)
                    except BackendError as e:
                        self.event("plugin", "ParameterFailed", f"plugin/{pid}", f"{sym}: {e}")
                        break

        # 4b. native windows: open/close when the spec's intent changes; a
        # window the user closed stays closed (docs/DESIGN.md, PluginHost)
        for pid, m in self.managed.items():
            self._sync_window(pid, m, desired.plugins.get(pid))

        self._serve_window_requests(desired)

        # 5. connections
        ports = graph.ports()
        present = graph.connections()
        want_edges: set[Edge] = {(e.src, e.dst) for e in desired.edges if e.resolved}
        for e in desired.edges:
            if not e.resolved:
                continue
            edge = (e.src, e.dst)
            if edge in present:
                self.owned.add(edge)  # declared, so ours to manage from now on
                continue
            if e.src not in ports or e.dst not in ports:
                continue  # plugin still starting; port registration will wake us
            try:
                graph.connect(*edge)
            except GraphError as err:
                self.event("connection", "ConnectFailed", f"connection/{e.raw_from}->{e.raw_to}", str(err))
                continue
            reason = "Restored" if edge in self.owned else "Connected"
            self._last_change = self.clock()
            self.owned.add(edge)
            self.event("connection", reason, f"connection/{e.raw_from}->{e.raw_to}", f"{edge[0]} -> {edge[1]}")
        for edge in list(self.owned - want_edges):
            if edge in present:
                try:
                    graph.disconnect(*edge)
                    self.event("connection", "Disconnected", f"connection/{edge[0]}->{edge[1]}", "no longer declared")
                except GraphError as err:
                    self.event("connection", "DisconnectFailed", f"connection/{edge[0]}->{edge[1]}", str(err))
                    continue
            self.owned.discard(edge)

        # 5b. MIDI into apps, over the sequencer; then their presets
        self._sync_app_midi(desired)
        self._sync_app_presets(desired, now)
        self._sync_device_presets(desired, now)

        # 6. MIDI CC routes (the router thread does the I/O)
        routes, problems = cc_routes(desired)
        if problems != self.cc_problems:
            for msg in set(problems) - set(self.cc_problems):
                self.event("midi", "CcUnmapped", "midi", msg)
        self.cc_problems = problems
        if self.cc_router is not None:
            self.cc_router.update(routes)

        self._publish(resources, desired, graph.ports(), graph.connections(), revision)

    def _sync_app_intents(self, desired: Desired) -> None:
        for pid in [p for p in self.app_intent if p not in desired.plugins]:
            del self.app_intent[pid]
        for pid, want in desired.plugins.items():
            if want.driver != "app":
                continue
            intent = self.app_intent.get(pid)
            if intent is None or intent.spec != want.spec or intent.ui != want.window:
                # new, or an apply changed the App or ui: follow the spec again
                self.app_intent[pid] = AppIntent(want.spec, want.window, want.window)
            if not self.app_intent[pid].running and pid in self.managed:
                self._stop_instance(pid, "closed (ui: false)")
                self.event("plugin", "WindowClosed", f"plugin/{pid}", "app closed (ui: false)", by="r7s")

    def _sync_app_midi(self, desired: Desired) -> None:
        wanted = {pid for pid, w in desired.plugins.items() if w.driver == "app" and w.spec.midi}
        for pid in [p for p in self.app_midi_status if p not in wanted]:
            del self.app_midi_status[pid]
            if self.app_midi is not None:
                self.app_midi.drop(pid)
        for pid in wanted:
            sources = [e.seq_src for e in desired.edges if e.app == pid and e.seq_src is not None]
            if self.app_midi is None:
                self.app_midi_status[pid] = (set(), "r7sd has no ALSA sequencer access")
            elif pid not in self.managed:
                self.app_midi_status[pid] = (set(), "the app isn't running")
            else:
                before = self.app_midi_status.get(pid, (set(), None))[0]
                connected, problem = self.app_midi.sync(pid, self.managed[pid].instance.pid, sources)
                for src in connected - before:
                    self.event("connection", "Connected", f"connection/{src[0]}:{src[1]}->{pid}:midi_in",
                               f"sequencer {src[0]}:{src[1]} -> {pid}")
                self.app_midi_status[pid] = (connected, problem)

    def _sync_app_presets(self, desired: Desired, now: float) -> None:
        """Send each app's preset once per start, `presetDelay` after it
        opens its MIDI input; again, live, when an apply changes it."""
        due = None
        for pid in [p for p in self.app_presets if p not in desired.plugins]:
            del self.app_presets[pid]
        for pid, want in desired.plugins.items():
            if want.driver != "app" or not want.app_preset_midi:
                self.app_presets.pop(pid, None)
                continue
            m = self.managed.get(pid)
            st = self.app_presets.setdefault(pid, {})
            st["name"] = want.preset_label
            if m is None:
                st.update(state="Pending", reason="the app isn't running", key=None)
                continue
            key = (m.instance.pid, want.app_preset_midi)
            if st.get("key") == key:
                continue  # sent to this run of the program
            if self.app_midi is None:
                st.update(state="Pending", reason="r7sd has no ALSA sequencer access")
                continue
            since = self.app_midi.input_since(pid, m.instance.pid, now)
            if since is None:
                st.update(state="Pending", reason="waiting for the app to open its MIDI input")
                continue
            if now < since + want.app_preset_delay:
                st.update(state="Pending", reason="waiting for the app to start up")
                due = min(due or 1e18, since + want.app_preset_delay)
                continue
            if (why := self.app_midi.send(pid, m.instance.pid, want.app_preset_midi)) is not None:
                st.update(state="Pending", reason=why)
                continue
            st.update(state="Sent", reason=None, key=key)
            self.event("plugin", "PresetLoaded", f"plugin/{pid}",
                       f"{want.preset_label}: {want.app_preset_note}")
        with self.lock:
            self._preset_due = due

    def _sync_device_presets(self, desired: Desired, now: float) -> None:
        """Send each hardware Device's preset the rig picks, `presetDelay`
        after the device's MIDI input appears; once per appearance, and again
        when the preset changes (docs/DESIGN.md, Device presets)."""
        for name in [d for d in self.device_presets if d not in desired.device_presets]:
            del self.device_presets[name]
        due = None
        for name, want in desired.device_presets.items():
            st = self.device_presets.setdefault(name, {})
            st["preset"] = want.preset
            if want.dest is None:  # gone: the next appearance sends again
                st.update(state="Waiting", reason=want.waiting, key=None, seen=None)
                continue
            if st.get("seen") is None or st["seen"][0] != want.dest:
                st["seen"] = (want.dest, now)  # (re)appeared, perhaps at a new address
                st["key"] = None
            key = (want.dest, want.messages)
            if st.get("key") == key:
                continue
            if self.app_midi is None:
                st.update(state="Waiting", reason="r7sd has no ALSA sequencer access")
                continue
            ready_at = st["seen"][1] + want.delay
            if now < ready_at:
                st.update(state="Waiting", reason=f"giving it {want.delay:g} s to start up")
                due = min(due or ready_at, ready_at)
                continue
            if (why := self.app_midi.send_to(want.dest, want.messages)) is not None:
                st.update(state="Error", reason=why)
                continue
            st.update(state="Sent", reason=None, key=key)
            self.event("device", "PresetLoaded", f"device/{name}", f"{want.preset}: {want.note}")
        if due is not None:
            with self.lock:
                self._preset_due = min(self._preset_due or due, due)

    def request_window(self, plugin: str, open_: bool, source: str, timeout: float = 10.0) -> tuple[int, dict]:
        """Called from API threads. Live state only: the YAML and what the
        spec enforces don't change, like a knob turned by hand."""
        req = WindowRequest(plugin, open_, source)
        with self.lock:
            self._window_requests.append(req)
        self.poke()
        if not req.done.wait(timeout):
            return 504, {"error": "r7sd didn't get to the request in time"}
        return req.result

    def _serve_window_requests(self, desired: Desired | None) -> None:
        with self.lock:
            reqs, self._window_requests = self._window_requests, []
        for req in reqs:
            try:
                req.result = self._window_request(req, desired)
            except Exception as e:  # never leave a caller waiting
                log.exception("window request failed")
                req.result = (500, {"error": str(e)})
            req.done.set()

    def request_state(self, plugin: str, timeout: float = 30.0) -> tuple[int, dict]:
        """A running VST3's state (Carla's form) and what a preset file needs
        to know about the plugin. Called from API threads."""
        req = WindowRequest(plugin, None, "api", kind="state")
        with self.lock:
            self._window_requests.append(req)
        self.poke()
        if not req.done.wait(timeout):
            return 504, {"error": "r7sd didn't get to the request in time"}
        return req.result

    def _state_request(self, want, m: Managed) -> tuple[int, dict]:
        plugin = want.plugin
        get_state = getattr(m.instance, "get_state", None)
        if plugin is None or plugin.format not in ("vst3", "vst2") or get_state is None:
            what = plugin.format if plugin else "this"
            return 409, {"error": f"{m.spec.id}: saving presets works for VST3 and VST2 plugins on Carla hosts, "
                         f"not {what} plugins on host {m.spec.host}"}
        try:
            state = get_state()
        except (BackendError, KeyError) as e:
            return 500, {"error": f"{m.spec.id}: can't get its state: {e}"}
        return 200, {"plugin": m.spec.id, **state, "name": plugin.name, "maker": plugin.maker,
                     "format": plugin.format, "classId": plugin.class_id, "uniqueId": plugin.unique_id,
                     "platform": plugin.platform}

    def _window_request(self, req: WindowRequest, desired: Desired | None) -> tuple[int, dict]:
        if desired is None:
            return 503, {"error": f"JACK is unavailable: {self.graph_error}"}
        want = desired.plugins.get(req.plugin)
        if want is None:
            rig = f"Rig/{desired.rig}" if desired.rig else "no active rig"
            return 404, {"error": f"no plugin {req.plugin!r} in the active rig ({rig})"}
        if want.driver == "app" and req.kind == "window":
            return self._app_window_request(req, want)
        m = self.managed.get(req.plugin)
        if m is None:
            return 409, {"error": f"{req.plugin} isn't running"}
        if req.kind == "state":
            return self._state_request(want, m)
        state, note = self._window_state(want, m)
        if state == "unsupported":
            return 409, {"error": f"{req.plugin}: {note}"}
        if (state == "open") == req.open:
            return 200, {"plugin": req.plugin, "window": state, "changed": False}
        try:
            m.instance.set_window(req.open)
        except BackendError as e:
            self.event("plugin", "WindowFailed", f"plugin/{req.plugin}", str(e))
            return 500, {"error": str(e)}
        verb = "opened" if req.open else "closed"
        self.event("plugin", "WindowOpened" if req.open else "WindowClosed", f"plugin/{req.plugin}",
                   f"window {verb} from {req.source}", by=req.source)
        return 200, {"plugin": req.plugin, "window": "open" if req.open else "closed", "changed": True}

    def _app_window_request(self, req: WindowRequest, want) -> tuple[int, dict]:
        """For an app, a window request starts or closes the program."""
        intent = self.app_intent.get(req.plugin)
        running = req.plugin in self.managed
        if intent is None:
            return 409, {"error": f"{req.plugin} isn't ready yet"}
        backend = self.backends.get(want.spec.host)
        if req.open and backend is not None and not backend.can_show_windows():
            return 409, {"error": "r7sd can't reach a graphical session ($DISPLAY/$WAYLAND_DISPLAY)"}
        if running:
            # Running: the tray hides and shows its windows; the program keeps playing.
            inst = self.managed[req.plugin].instance
            if req.open == inst.window:
                return 200, {"plugin": req.plugin, "window": "open" if req.open else "closed", "changed": False}
            if req.open and inst.show():
                self.event("plugin", "WindowOpened", f"plugin/{req.plugin}", f"shown from {req.source}",
                           by=req.source)
                return 200, {"plugin": req.plugin, "window": "open", "changed": True}
            if not req.open and inst.hide():
                self.event("plugin", "WindowClosed", f"plugin/{req.plugin}",
                           f"hidden from {req.source} (still running)", by=req.source)
                return 200, {"plugin": req.plugin, "window": "closed", "changed": True}
            if req.open:
                return 409, {"error": f"can't show {req.plugin}'s window"}
            # no window r7s can hide (no X11?): quit it instead, below
        elif req.open == intent.running:
            return 200, {"plugin": req.plugin, "window": "opening" if req.open else "closed", "changed": False}
        intent.running = req.open
        if req.open:
            self.crashes.pop(req.plugin, None)
            self.poke()  # the next pass starts it
            self.event("plugin", "WindowOpened", f"plugin/{req.plugin}", f"app started from {req.source}",
                       by=req.source)
            return 200, {"plugin": req.plugin, "window": "opening", "changed": True}
        self._stop_instance(req.plugin, f"closed from {req.source}")
        self.event("plugin", "WindowClosed", f"plugin/{req.plugin}", f"app closed from {req.source}", by=req.source)
        return 200, {"plugin": req.plugin, "window": "closed", "changed": True}

    def _window_state(self, want, m: Managed) -> tuple[str, str | None]:
        """("open" | "closed" | "unsupported", why it's unsupported)."""
        if want.driver == "app":  # running; the tray may have hidden its window
            return ("open" if getattr(m.instance, "window", True) else "closed"), None
        host = self._host_specs.get(m.spec.host)
        if host is None or not DRIVERS[host.driver].ui:
            driver = host.driver if host else "?"
            return "unsupported", f"host {m.spec.host} ({driver}) can't show plugin windows"
        if host.display.value == "never":
            return "unsupported", f"host {m.spec.host} has display: never"
        if not want.windows_possible or not getattr(m.instance, "has_window", False):
            name = want.plugin.name if want.plugin else m.spec.id
            return "unsupported", f"{name} has no native window"
        backend = self.backends.get(m.spec.host)
        if backend is not None and not getattr(backend, "can_show_windows", lambda: True)():
            return "unsupported", "r7sd can't reach a graphical session ($DISPLAY/$WAYLAND_DISPLAY)"
        return ("open" if getattr(m.instance, "window", False) else "closed"), None

    def _sync_window(self, pid: str, m: Managed, want) -> None:
        inst = m.instance
        for ev in getattr(inst, "take_events", list)():
            if ev["kind"] == "window":
                if ev["by"] == "crash":
                    self.event("plugin", "WindowClosed", f"plugin/{pid}", "its window crashed", by="crash")
                else:
                    reason = "WindowOpened" if ev["open"] else "WindowClosed"
                    self.event("plugin", reason, f"plugin/{pid}",
                               f"window {'opened' if ev['open'] else 'closed'} by the user", by="user")
            elif ev["kind"] == "error":
                self.event("plugin", "PluginError", f"plugin/{pid}", ev["message"])
        if want is None or want.driver == "app" or not getattr(inst, "has_window", False):
            return  # an app's window is the program: _sync_app_intents handles it
        backend = self.backends.get(m.spec.host)
        target = want.window
        if target and backend is not None and not getattr(backend, "can_show_windows", lambda: True)():
            if m.spec.host not in self._no_display:
                self._no_display.add(m.spec.host)
                self.event("host", "NoDisplay", f"host/{m.spec.host}",
                           "plugins asked for windows, but r7sd can't reach a graphical session; running headless")
            target = False
        if target == m.window:
            return
        was_open = getattr(inst, "window", False)
        try:
            inst.set_window(target)
        except BackendError as e:
            self.event("plugin", "WindowFailed", f"plugin/{pid}", str(e))
            return
        m.window = target
        if target != was_open:
            self.event("plugin", "WindowOpened" if target else "WindowClosed", f"plugin/{pid}",
                       f"window {'opened' if target else 'closed'} ({'ui: true' if target else 'spec changed'})",
                       by="r7s")

    def _sync_hosts(self, resources: LoadResult) -> None:
        """Make one backend per PluginHost; rebuild a host's backend (and
        restart only its plugins) when its settings change."""
        specs = host_specs(resources)
        self._host_specs = specs
        self._stored_hosts = {r.name for r in resources.of_kind("PluginHost")}
        for name in [n for n in self._host_keys if n not in specs]:
            self._stop_host_plugins(name, f"PluginHost {name} was deleted")
            self._close_backend(name)
            self._host_keys.pop(name, None)
            self._host_errors.pop(name, None)
        for name, spec in specs.items():
            key = self._backend_key(name, spec, resources)
            if name in self._host_keys and self._host_keys[name] == key:
                backend = self.backends.get(name)
                if backend is not None and hasattr(backend, "display"):
                    backend.display = spec.display.value  # live: only opens and closes windows
                continue
            if name in self._host_keys:
                n = self._stop_host_plugins(name, f"PluginHost {name} changed; restarting")
                self.event("host", "HostChanged", f"host/{name}",
                           "settings changed" + (f"; restarting {n} plugin(s)" if n else ""))
            self._host_keys[name] = key
            self._close_backend(name)
            self._host_errors.pop(name, None)
            self._no_display.discard(name)
            try:
                backend = self._make_backend(name, spec, resources)
            except BackendError as e:
                self._host_errors[name] = str(e)
                self.event("host", "HostProblem", f"host/{name}", str(e))
                continue
            self.backends[name] = backend
            if hasattr(backend, "on_change"):
                backend.on_change = self.poke  # e.g. a window closed by the user
            for problem in backend.problems():
                self.event("host", "HostProblem", f"host/{name}", problem)

    def _stop_host_plugins(self, host: str, why: str) -> int:
        pids = [pid for pid, m in self.managed.items() if m.spec.host == host]
        for pid in pids:
            self._stop_instance(pid, why)
        return len(pids)

    def _hosts_status(self) -> dict:
        out = {}
        for name, spec in self._host_specs.items():
            backend = self.backends.get(name)
            problems = backend.problems() if backend else [self._host_errors.get(name, "not started")]
            out[name] = {
                "driver": spec.driver,
                "builtin": name == BUILTIN_HOST and name not in self._stored_hosts,
                "display": spec.display.value,
                "info": backend.info() if backend else None,
                "problems": problems,
                "plugins": sorted(pid for pid, m in self.managed.items() if m.spec.host == name),
            }
        return out

    def _stop_instance(self, pid: str, why: str) -> None:
        m = self.managed.pop(pid, None)
        if m is None:
            return
        m.instance.stop()
        self._last_change = self.clock()
        prefix = m.spec.client + ":"
        self.owned = {e for e in self.owned if not (e[0].startswith(prefix) or e[1].startswith(prefix))}
        self.event("plugin", "Stopped", f"plugin/{pid}", why)

    # --- status ------------------------------------------------------------

    def _publish(self, resources: LoadResult, desired: Desired | None, ports, present, revision: int) -> None:
        now = self.clock()
        rigs = {}
        for r in resources.of_kind("Rig"):
            stored = self.store.get("Rig", r.name)
            rigs[r.name] = {"phase": "Inactive", "generation": stored.generation if stored else None}
        devices = {}
        if desired is not None:
            for name, res in desired.devices.items():
                devices[name] = {
                    "present": res.present,
                    "device": res.device.description if res.device else None,
                    "capture": res.nodes["capture"].label if "capture" in res.nodes else None,
                    "playback": res.nodes["playback"].label if "playback" in res.nodes else None,
                    "errors": dict(res.errors),
                }
        if desired is not None and desired.rig in rigs:
            plugins = {}
            ready = True
            for pid, want in desired.plugins.items():
                m = self.managed.get(pid)
                rec = self.crashes.get(pid)
                st = {"uri": want.spec.uri, "host": want.spec.host, "client": want.spec.client,
                      "restarts": rec.restarts if rec else 0}
                if m is not None:
                    up = all(want.jack_port(p.symbol) in ports
                             for p in (want.plugin.ports if want.plugin else [])
                             if p.type in ("audio", "midi", "cv")
                             and not (want.driver == "app" and p.type == "midi"))  # apps: MIDI over the sequencer
                    st.update(state="Running" if up else "Starting", pid=m.instance.pid,
                              uptime=round(now - m.started_at, 1))
                    st["window"], note = self._window_state(want, m)
                    if note:
                        st["windowNote"] = note
                    ready &= up
                    if (ps := self.app_presets.get(pid)) is not None:
                        st["preset"] = {k: v for k, v in ps.items() if k != "key"}
                        ready &= ps.get("state") == "Sent"  # Progressing while an app boots
                elif (intent := self.app_intent.get(pid)) is not None and not intent.running:
                    st.update(state="Closed", window="closed")  # not a problem: the user closed it
                else:
                    ready = False
                    st["state"] = "CrashLoop" if rec and rec.restarts else "Waiting"
                    if rec:
                        st.update(lastExit=rec.last_exit, lastError=rec.last_error,
                                  retryIn=max(0.0, round(rec.next_attempt - now, 1)), log=rec.tail)
                plugins[pid] = st
            conns = []
            closed_apps = {pid for pid, st in plugins.items() if st.get("state") == "Closed"}
            closed_clients = {desired.plugins[pid].spec.client + ":" for pid in closed_apps}
            for e in desired.edges:
                c = {"section": e.section, "from": e.raw_from, "to": e.raw_to,
                     "jackFrom": e.src, "jackTo": e.dst}
                if e.app is not None:
                    c["via"] = "alsa-seq"
                    if e.seq_src is not None:
                        c["jackFrom"] = f"seq {e.seq_src[0]}:{e.seq_src[1]}"
                    c["jackTo"] = f"{e.app}:midi_in (seq)"
                if not e.resolved:
                    c.update(state="Unresolved", reason=e.reason)
                    ready = False
                elif e.app in closed_apps or any(
                        (x or "").startswith(cl) for x in (e.src, e.dst) for cl in closed_clients):
                    c.update(state="Pending", reason="app closed")
                elif e.app is not None:
                    connected, problem = self.app_midi_status.get(e.app, (set(), "not checked yet"))
                    if e.seq_src in connected:
                        c["state"] = "Connected"
                    else:
                        c.update(state="Pending", reason=problem or "waiting for the app")
                        ready = False
                elif (e.src, e.dst) in present:
                    c["state"] = "Connected"
                else:
                    c.update(state="Pending", reason="waiting for ports")
                    ready = False
                conns.append(c)
            phase = "Ready" if ready and not desired.errors else (
                "Degraded" if any(p["state"] == "CrashLoop" for p in plugins.values())
                or any(c["state"] == "Unresolved" for c in conns) or desired.errors else "Progressing")
            rigs[desired.rig].update(
                phase=phase, active=True, observedGeneration=desired.generation,
                xruns=self.rig_xruns.get(desired.rig, 0),
                plugins=plugins, connections=conns, errors=list(desired.errors),
                devicePresets={name: {k: v for k, v in st.items() if k not in ("key", "seen")}
                               for name, st in self.device_presets.items()},
            )
        hosts = self._hosts_status()
        status = {
            "jack": {"connected": self.graph is not None and self.graph.alive(), "error": self.graph_error},
            "hardware": {"error": self.hw_error},
            "hosts": hosts,
            "problems": [f"host/{name}: {p}" for name, h in hosts.items() for p in h["problems"]],
            "activeRig": desired.rig if desired else None,
            "rigs": rigs,
            "devices": devices,
            "ownedConnections": len(self.owned),
            "xruns": self.xruns_total,
            "cpuLoad": self.cpu_load,
            "log": self.log.backend,
            "midi": self._midi_status(),
            "passes": self.passes,
            "revision": revision,
        }
        if self.graph is not None and hasattr(self.graph, "sample_rate"):
            try:
                status["jack"].update(sampleRate=self.graph.sample_rate, bufferSize=self.graph.buffer_size)
            except Exception:
                pass
        with self.lock:
            self.status = status
            self.reconciled_revision = revision
        for hook in self.pass_hooks:
            try:
                hook(resources)
            except Exception:
                log.exception("pass hook failed")
        for listener in self.status_listeners:
            try:
                listener(status)
            except Exception:
                log.exception("status listener failed")

    def _apply_log_config(self, resources: LoadResult) -> None:
        cfgs = resources.of_kind("Config")
        spec = cfgs[0].resource.spec.log if cfgs else None
        self.log_cc_values = bool(spec and spec.midi_cc)
        want = spec.backend if spec else "auto"
        if self._make_sink is None:
            return
        if self._log_backend is None:
            self._log_backend = want  # the daemon opened the sink for this setting
            return
        if want != self._log_backend:
            old = self.log.backend
            sink = self._make_sink(want)
            with self.log._lock:
                for s in self.log.sinks:
                    s.close()
                self.log.sinks = [sink]
            self._log_backend = want
            self.event("system", "LogBackendChanged", "r7sd", f"event log: {old} -> {sink.name}")

    # --- observations that only produce events -------------------------------

    def _note_rig_change(self, desired: Desired) -> None:
        if desired.rig != self._last_rig:
            if desired.rig:
                self.event("system", "RigActivated", f"rig/{desired.rig}",
                           f"active rig is now {desired.rig}" + (f" (was {self._last_rig})" if self._last_rig else ""))
            else:
                self.event("system", "RigDeactivated", f"rig/{self._last_rig}", "no active rig")
            self._last_rig = desired.rig

    def _note_devices(self, desired: Desired) -> None:
        for name, res in desired.devices.items():
            was = self._device_present.get(name)
            if was is None:
                self._device_present[name] = res.present
                if not res.present:
                    self.event("device", "DeviceDisconnected", f"device/{name}",
                               res.errors.get("device", "not present"))
                continue
            if res.present != was:
                self._device_present[name] = res.present
                if res.present:
                    self.event("device", "DeviceConnected", f"device/{name}", res.label or name)
                else:
                    self.event("device", "DeviceDisconnected", f"device/{name}",
                               res.errors.get("device", "not present"))
        for name in list(self._device_present):
            if name not in desired.devices:
                del self._device_present[name]

    def _note_audio_engine(self, graph: Graph) -> None:
        sr = getattr(graph, "sample_rate", None)
        try:
            sr = sr() if callable(sr) else sr
        except Exception:
            sr = None
        if sr and self._sample_rate and sr != self._sample_rate:
            self.event("device", "SampleRateChanged", "jack", f"{self._sample_rate} Hz -> {sr} Hz",
                       old=self._sample_rate, new=sr)
        if sr:
            self._sample_rate = sr
        if hasattr(graph, "cpu_load"):
            try:
                self.cpu_load = round(float(graph.cpu_load()), 2)
            except Exception:
                self.cpu_load = None
        drain = getattr(graph, "drain_xruns", None)
        xruns = drain() if drain else []
        if not xruns:
            return
        rig = self._last_rig
        # PipeWire reconfigures its graph when clients come and go, which
        # often costs one cycle; flag those so they aren't read as overload.
        change = self.clock() - self._last_change < XRUN_CHANGE_WINDOW
        note = ", during a graph change" if change else ""
        self.xruns_total += len(xruns)
        if rig:
            self.rig_xruns[rig] = self.rig_xruns.get(rig, 0) + len(xruns)
        # One event per xrun, unless it's a burst: then one summary event.
        if len(xruns) <= 3:
            for t, delay in xruns:
                self.event("xrun", "Xrun", f"rig/{rig}" if rig else "jack",
                           f"xrun (delay {delay:.0f} us, DSP load {self.cpu_load}%{note})",
                           delay_usecs=round(delay), cpu_load=self.cpu_load, at=round(t, 6),
                           graph_change=change or None)
        else:
            worst = max(d for _, d in xruns)
            self.event("xrun", "Xrun", f"rig/{rig}" if rig else "jack",
                       f"{len(xruns)} xruns (worst delay {worst:.0f} us, DSP load {self.cpu_load}%{note})",
                       count=len(xruns), delay_usecs=round(worst), cpu_load=self.cpu_load,
                       graph_change=change or None)

    def apply_cc(self, plugin_id: str, symbol: str, value: float) -> None:
        """Called on the CC router thread. Updates `live` only, never `applied`."""
        m = self.managed.get(plugin_id)
        if m is None or not m.instance.alive():
            return
        m.instance.set_param(symbol, value)
        m.live[symbol] = value
        self._notify_param(plugin_id, symbol, value)
        if self.log_cc_values:
            self.event("midi", "CcValue", f"plugin/{plugin_id}", f"{symbol} = {value:g}",
                       symbol=symbol, value=round(value, 6))

    def _notify_param(self, plugin_id: str, symbol: str, value: float) -> None:
        for fn in self.param_listeners:
            try:
                fn(plugin_id, symbol, value)
            except Exception:
                log.debug("param listener failed", exc_info=True)

    def _midi_status(self) -> dict:
        r = self.cc_router
        if r is None:
            return {"enabled": False, "problems": list(self.cc_problems)}
        return {
            "enabled": r.stats.error is None,
            "error": r.stats.error,
            "routes": len(r.table.routes),
            "subscribed": [f"{c}:{p}" for c, p in r.stats.subscribed],
            "events": r.stats.events,
            "applied": r.stats.applied,
            "problems": list(self.cc_problems),
        }

    def live_params(self, plugin_id: str) -> dict[str, float] | None:
        """Last values r7s sent to a running instance (includes CC-driven changes)."""
        m = self.managed.get(plugin_id)
        return dict(m.live) if m else None
