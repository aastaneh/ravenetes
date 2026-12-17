"""In-memory backend for tests: instances register their ports on a FakeGraph."""

from __future__ import annotations

from ..hosts import DRIVERS, jack_port_name
from ..jackgraph import FakeGraph
from ..lv2.world import PluginWorld
from .base import BackendError, InstanceSpec


class FakeInstance:
    _next_pid = 10000

    def __init__(self, backend: FakeBackend, spec: InstanceSpec, params: dict[str, float]):
        self.backend = backend
        self.spec = spec
        self.launch_params = dict(params)
        self.target = spec.preset_path or spec.uri
        self.params = dict(params)
        self.sets: list[tuple[str, float]] = []
        self._rc: int | None = None
        self.death: str | None = None  # like Carla's: died, its process lives on
        self.reaped = False
        self.shared = backend.shared  # all instances share one "process"
        if backend.shared:
            self._pid = backend.shared_pid
        else:
            FakeInstance._next_pid += 1
            self._pid = FakeInstance._next_pid
        plugin = backend.world.get(spec.uri)
        ports = {}
        if plugin is not None:
            for p in plugin.ports:
                name = jack_port_name(backend.driver, plugin, p)
                if p.type in ("audio", "cv"):
                    ports[name] = "audio"
                elif p.type == "midi":
                    ports[name] = "midi"
        # Windows, like Carla: only if the driver has them and the plugin has a UI.
        self.has_window = DRIVERS[backend.driver].ui and bool(plugin and plugin.has_ui)
        self.window = backend.driver == "app"  # an app's window comes up with it
        self.window_calls: list[bool] = []
        self.events: list[dict] = []
        backend.graph.add_client(spec.client, ports)

    @property
    def pid(self) -> int | None:
        return self._pid

    def alive(self) -> bool:
        return self._rc is None and self.death is None

    def exit_code(self) -> int | None:
        return self._rc

    def set_param(self, symbol: str, value: float) -> None:
        if not self.alive():
            raise BackendError(f"{self.spec.client} is not running")
        self.params[symbol] = value
        self.sets.append((symbol, value))

    def get_state(self) -> dict:
        """What the Carla helper's getState gives. A VST3: Carla's form of a
        state whose component is b"state of <id>". A VST2 through the Wine
        bridge: a bank file of that chunk (fxID 'AnDl'); native: no chunk,
        values [0.25, 0.75], program "Dorje"."""
        import base64  # noqa: PLC0415

        from .. import fxp  # noqa: PLC0415
        from ..vstpreset import VstPreset, to_carla  # noqa: PLC0415

        if not self.alive():
            raise BackendError(f"{self.spec.client} is not running")
        state = f"state of {self.spec.id}".encode()
        if self.spec.format == "vst2":
            chunk = None
            if self.spec.platform != "native":
                chunk = base64.b64encode(fxp.build(fxp.FxPreset("FBCh", 0x416E446C, chunk=state))).decode()
            return {"chunk": chunk, "params": [0.25, 0.75], "program": "Dorje", "programIndex": 1}
        return {"chunk": to_carla(VstPreset("0" * 32, state)), "params": [], "program": None}

    def set_window(self, open_: bool) -> None:
        if not self.has_window:
            raise BackendError(f"{self.spec.client} has no native window")
        self.window = open_
        self.window_calls.append(open_)

    def user_closes_window(self) -> None:
        self.window = False
        self.events.append({"kind": "window", "open": False, "by": "user"})

    def take_events(self) -> list[dict]:
        out, self.events = self.events, []
        return out

    @property
    def exit_zero_is_close(self) -> bool:
        return self.backend.driver == "app"  # like AppInstance: its window is the program

    def hide(self) -> bool:
        self.window = False
        return True

    def show(self) -> bool:
        self.window = True
        return True

    def user_closes_app(self) -> None:
        """The user closed an app's window: the program exits with 0."""
        self._rc = 0
        self.backend.graph.remove_client(self.spec.client)

    def bridge_dies(self) -> None:
        """Like a Carla plugin whose bridge died: the helper lives on, and so
        does the JACK client, silent, until reap()."""
        self.death = "its plugin bridge stopped (it crashed or was killed)"

    def reap(self) -> None:
        self.reaped = True
        self.backend.graph.remove_client(self.spec.client)

    def crash(self, rc: int = -11) -> None:
        self._rc = rc
        self.backend.graph.remove_client(self.spec.client)

    def stop(self, timeout: float = 2.0) -> None:
        if self.alive():
            self._rc = 0
            self.backend.graph.remove_client(self.spec.client)
        self.backend.stopped.append(self.spec.id)

    def output_tail(self, n: int = 20) -> list[str]:
        return [] if self.alive() else [f"exited with {self._rc}"]


class FakeBackend:
    name = "fake"

    def __init__(self, world: PluginWorld, graph: FakeGraph, driver: str = "jalv", shared: bool = False):
        self.world = world
        self.graph = graph
        self.driver = driver
        self.shared = shared
        self.shared_pid = 50000
        self.display_ok = True
        self.closed = 0
        self.instances: list[FakeInstance] = []
        self.stopped: list[str] = []
        self.fail_start: set[str] = set()

    def start(self, spec: InstanceSpec, params: dict[str, float]) -> FakeInstance:
        if spec.id in self.fail_start:
            raise BackendError(f"cannot start {spec.id}")
        inst = FakeInstance(self, spec, params)
        self.instances.append(inst)
        return inst

    def problems(self) -> list[str]:
        return []

    def can_show_windows(self) -> bool:
        return self.display_ok

    def close(self) -> None:
        self.closed += 1

    def crash_shared(self, rc: int = -11) -> None:
        """The shared process died: every instance goes with it."""
        for inst in self.instances:
            if inst.alive():
                inst.crash(rc)

    def info(self) -> dict:
        return {"backend": self.name}

    def latest(self, plugin_id: str) -> FakeInstance:
        return [i for i in self.instances if i.spec.id == plugin_id][-1]
