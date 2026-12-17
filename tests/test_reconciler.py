import yaml
import pytest

from r7s.backend.fake import FakeBackend
from r7s.hw.inventory import Hardware
from r7s.hw.pipewire import HwGraph, PipeWireError
from r7s.jackgraph import FakeGraph
from r7s.lv2.world import PluginWorld
from r7s.reconciler import Reconciler
from r7s.store import Store

from . import pwfake
from .conftest import LV2_DIR

AMP = "urn:r7s:test:amp"
SYNTH = "urn:r7s:test:synth"
SCARLETT_IN = "Scarlett 2i2 USB Analog Stereo:capture_FL"
SCARLETT_OUT_L = "Scarlett 2i2 USB Analog Stereo:playback_FL"
SCARLETT_OUT_R = "Scarlett 2i2 USB Analog Stereo:playback_FR"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Rig:
    """Harness: a store, fake JACK graph with a Scarlett, and a reconciler."""

    def __init__(self, tmp_path):
        self.store = Store(tmp_path)
        self.store.load()
        self.world = PluginWorld.load([LV2_DIR], cache_dir=False)
        self.graph = FakeGraph()
        self.hw_dump = pwfake.scarlett()
        self.plug_scarlett(True)
        self.backend = FakeBackend(self.world, self.graph)  # the built-in jalv host
        self.backends = {"jalv": self.backend}
        self.made: list[str] = []  # host names, each time a backend was (re)made
        self.clock = Clock()
        self.hw_fail = False
        self.cards = None  # sysfs cards (None: unknown)
        self.seq = None  # sequencer ports (None: unknown)
        self.r = Reconciler(
            self.store,
            make_backend=self.make_backend,
            make_graph=lambda cb: self.graph,
            make_world=lambda res: self.world,
            hw_snapshot=self.snapshot,
            clock=self.clock,
        )

    def make_backend(self, name, spec, res):
        self.made.append(name)
        return self.backends.setdefault(name, FakeBackend(
            self.world, self.graph, driver=spec.driver,
            shared=spec.driver == "carla" and spec.settings.process == "shared"))

    def snapshot(self):
        if self.hw_fail:
            raise PipeWireError("pw-dump not found")
        return Hardware(HwGraph.from_dump(self.hw_dump), self.cards, self.seq)

    def plug_scarlett(self, on: bool):
        client = "Scarlett 2i2 USB Analog Stereo"
        if on:
            self.graph.add_client(client, {"capture_FL": "audio", "capture_FR": "audio",
                                           "playback_FL": "audio", "playback_FR": "audio"})
            self.hw_dump = pwfake.scarlett()
        else:
            self.graph.remove_client(client)
            self.hw_dump = []

    def put(self, text: str):
        for doc in yaml.safe_load_all(text):
            self.store.put(doc["kind"], doc.get("metadata", {}).get("name", "default"), doc, "test")

    def sync(self, passes: int = 2):
        for _ in range(passes):
            self.r._hw_dirty = True
            self.r.reconcile_once()
        return self.r.status

    def rig_status(self, name="r"):
        return self.r.status["rigs"][name]


DEVICE = """
apiVersion: r7s/v1
kind: Device
metadata: {name: scarlett}
spec: {usb: "1235:8210"}
---
apiVersion: r7s/v1
kind: ActiveRig
metadata: {name: current}
spec: {rig: r}
"""


def rig_doc(name="r", plugins="", audio="", midi=""):
    return f"""
apiVersion: r7s/v1
kind: Rig
metadata: {{name: {name}}}
spec:
  plugins: {plugins or "[]"}
  connections:
    audio: {audio or "[]"}
    midi: {midi or "[]"}
"""


BASIC = rig_doc(
    plugins=f"[{{id: amp, lv2: '{AMP}', parameters: {{gain: 6, mode: Lead}}}}]",
    audio="[{from: 'scarlett:capture_1', to: 'amp:in'}, {from: 'amp:out', to: 'scarlett:playback_l'},"
          " {from: 'amp:out', to: 'scarlett:playback_r'}]",
)


@pytest.fixture
def h(tmp_path):
    return Rig(tmp_path)


def test_bring_up(h):
    h.put(DEVICE + "---" + BASIC)
    st = h.sync()
    inst = h.backend.latest("amp")
    assert inst.spec.client == "r7s-amp"
    assert inst.launch_params["gain"] == 6.0 and inst.launch_params["mode"] == 2.0
    assert "bypass" not in inst.launch_params  # default, not explicit
    assert h.graph.edges == {
        (SCARLETT_IN, "r7s-amp:in"), ("r7s-amp:out", SCARLETT_OUT_L), ("r7s-amp:out", SCARLETT_OUT_R)}
    rs = h.rig_status()
    assert rs["phase"] == "Ready" and rs["active"] and rs["plugins"]["amp"]["state"] == "Running"
    assert st["devices"]["scarlett"]["present"] is True
    assert inst.sets == []  # launch params already applied


def test_param_change_is_live_not_restart(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    h.put(BASIC.replace("gain: 6", "gain: -3"))
    h.sync()
    assert len(h.backend.instances) == 1
    assert h.backend.latest("amp").sets == [("gain", -3.0)]


def test_removed_param_returns_to_default(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    h.put(BASIC.replace("gain: 6, mode: Lead", "mode: Lead"))
    h.sync()
    assert h.backend.latest("amp").sets == [("gain", 0.0)]


def test_live_tweak_persists_until_spec_changes(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    inst = h.backend.latest("amp")
    inst.params["gain"] = 12.0  # someone turned the knob in a native UI
    h.sync()
    assert inst.sets == []  # not reverted
    h.put(BASIC.replace("gain: 6", "gain: 3"))
    h.sync()
    assert inst.sets == [("gain", 3.0)]


def test_uri_change_restarts_only_that_plugin(h):
    two = rig_doc(plugins=f"[{{id: a, lv2: '{AMP}'}}, {{id: b, lv2: '{AMP}'}}]",
                  audio="[{from: 'a:out', to: 'b:in'}]")
    h.put(DEVICE + "---" + two)
    h.sync()
    a1 = h.backend.latest("a")
    h.put(two.replace(f"{{id: b, lv2: '{AMP}'}}", f"{{id: b, lv2: '{SYNTH}'}}"))
    h.sync()
    assert h.backend.latest("a") is a1 and a1.alive()
    assert h.backend.stopped == ["b"]
    assert h.backend.latest("b").spec.uri == SYNTH
    # a:out -> b:in no longer resolves to an existing port on the synth
    assert h.rig_status()["connections"][0]["state"] == "Pending"


def test_crash_restart_with_backoff_and_edge_restore(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    h.backend.latest("amp").crash(-11)
    h.sync(1)
    rs = h.rig_status()
    assert rs["plugins"]["amp"]["state"] == "CrashLoop" and rs["phase"] == "Degraded"
    assert rs["plugins"]["amp"]["restarts"] == 1
    assert len(h.backend.instances) == 1  # still backing off
    h.clock.t += 1.5
    h.sync()
    assert len(h.backend.instances) == 2 and h.backend.latest("amp").alive()
    assert (SCARLETT_IN, "r7s-amp:in") in h.graph.edges
    reasons = [e.reason for e in h.r.events]
    assert "Crashed" in reasons and "Restored" in reasons
    # Second crash backs off longer.
    h.backend.latest("amp").crash()
    h.sync(1)
    h.clock.t += 1.5
    h.sync()
    assert len(h.backend.instances) == 2
    h.clock.t += 1.0
    h.sync()
    assert len(h.backend.instances) == 3


def test_external_disconnect_is_restored(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    h.graph.disconnect("r7s-amp:out", SCARLETT_OUT_L)
    h.sync()
    assert ("r7s-amp:out", SCARLETT_OUT_L) in h.graph.edges
    assert any(e.reason == "Restored" for e in h.r.events)


def test_foreign_edges_are_left_alone(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    h.graph.add_client("browser", {"out_l": "audio"})
    h.graph.connect("browser:out_l", SCARLETT_OUT_L)
    h.graph.connect("browser:out_l", "r7s-amp:in")  # even onto r7s ports
    h.put(BASIC.replace(", {from: 'amp:out', to: 'scarlett:playback_r'}", ""))
    h.sync()
    assert ("browser:out_l", SCARLETT_OUT_L) in h.graph.edges
    assert ("browser:out_l", "r7s-amp:in") in h.graph.edges
    assert ("r7s-amp:out", SCARLETT_OUT_R) not in h.graph.edges  # ours, undeclared


def test_rig_switch_keeps_matching_instances(h):
    other = rig_doc(name="r2", plugins=f"[{{id: amp, lv2: '{AMP}', parameters: {{bypass: true}}}},"
                                       f" {{id: synth, lv2: '{SYNTH}'}}]",
                    audio="[{from: 'synth:out_l', to: 'amp:in'}]")
    h.put(DEVICE + "---" + BASIC + "---" + other)
    h.sync()
    amp = h.backend.latest("amp")
    h.put("apiVersion: r7s/v1\nkind: ActiveRig\nmetadata: {name: current}\nspec: {rig: r2}\n")
    h.sync()
    assert h.backend.latest("amp") is amp  # same id + uri: no restart
    assert sorted(amp.sets) == [("bypass", 1.0), ("gain", 0.0), ("mode", 1.0)]
    assert h.graph.edges == {("r7s-synth:out_l", "r7s-amp:in")}
    assert h.r.status["rigs"]["r"]["phase"] == "Inactive"
    assert h.r.status["rigs"]["r2"]["phase"] == "Ready"


def test_device_unplug_and_replug(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    h.plug_scarlett(False)
    h.sync()
    rs = h.rig_status()
    assert rs["phase"] == "Degraded"
    unresolved = [c for c in rs["connections"] if c["state"] == "Unresolved"]
    assert len(unresolved) == 3
    assert "usb device 1235:8210 is not connected" in unresolved[0]["reason"]
    assert h.r.status["devices"]["scarlett"]["present"] is False
    h.plug_scarlett(True)
    h.sync()
    assert h.rig_status()["phase"] == "Ready" and len(h.graph.edges) == 3


def test_no_pipewire_degrades_device_edges_only(h):
    h.hw_fail = True
    h.put(DEVICE + "---" + rig_doc(
        plugins=f"[{{id: a, lv2: '{AMP}'}}, {{id: b, lv2: '{AMP}'}}]",
        audio="[{from: 'a:out', to: 'b:in'}, {from: 'b:out', to: 'scarlett:playback_1'}]"))
    h.sync()
    conns = h.rig_status()["connections"]
    assert conns[0]["state"] == "Connected"
    assert conns[1]["state"] == "Unresolved" and "pw-dump not found" in conns[1]["reason"]


def test_deactivate_stops_everything(h):
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    h.store.delete("ActiveRig", "current")
    h.sync()
    assert h.backend.stopped == ["amp"] and h.graph.edges == set()
    assert h.r.status["activeRig"] is None


def test_start_failure_backs_off(h):
    h.backend.fail_start.add("amp")
    h.put(DEVICE + "---" + BASIC)
    h.sync()
    st = h.rig_status()["plugins"]["amp"]
    assert st["state"] == "Waiting" and "cannot start amp" in st["lastError"]
    h.backend.fail_start.clear()
    h.clock.t += 1.1
    h.sync()
    assert h.rig_status()["plugins"]["amp"]["state"] == "Running"


def test_ui_flag_never_reaches_the_backend_or_restarts(h):
    h.put(DEVICE + "---" + BASIC.replace(f"lv2: '{AMP}'", f"lv2: '{AMP}', ui: true"))
    h.sync()
    inst = h.backend.latest("amp")
    assert inst.spec.ui is False
    h.put(BASIC)  # ui flag removed: same instance, no restart
    h.sync()
    assert h.backend.latest("amp") is inst and h.backend.stopped == []


HOSTS = """
apiVersion: r7s/v1
kind: PluginHost
metadata: {name: dev}
spec: {driver: jalv, jalv: {path: /opt/dev/jalv}}
"""

TWO_HOSTS = rig_doc(plugins=f"[{{id: amp, lv2: '{AMP}'}}, {{id: syn, lv2: '{SYNTH}', host: dev}}]")


def test_plugins_run_on_their_own_hosts(h):
    h.put(DEVICE + "---" + HOSTS + "---" + TWO_HOSTS)
    st = h.sync()
    assert [i.spec.id for i in h.backend.instances] == ["amp"]
    assert [i.spec.id for i in h.backends["dev"].instances] == ["syn"]
    assert h.rig_status()["plugins"]["syn"]["host"] == "dev"
    assert st["hosts"]["dev"]["plugins"] == ["syn"] and st["hosts"]["jalv"]["builtin"]


def test_changing_a_host_restarts_only_its_plugins(h):
    h.put(DEVICE + "---" + HOSTS + "---" + TWO_HOSTS)
    h.sync()
    amp, syn = h.backend.latest("amp"), h.backends["dev"].latest("syn")
    h.put(HOSTS.replace("/opt/dev/jalv", "/opt/dev2/jalv"))
    h.sync()
    assert h.backend.latest("amp") is amp and amp.alive()
    assert h.backends["dev"].latest("syn") is not syn and not syn.alive()
    assert any(e.reason == "HostChanged" and e.object == "host/dev" for e in h.r.events)


def test_moving_a_plugin_to_another_host_restarts_it(h):
    h.put(DEVICE + "---" + HOSTS + "---" + TWO_HOSTS)
    h.sync()
    amp = h.backend.latest("amp")
    h.put(TWO_HOSTS.replace("id: amp, lv2", "id: amp, host: dev, lv2"))
    h.sync()
    assert not amp.alive() and h.backends["dev"].latest("amp").alive()


def test_config_default_host_and_unchanged_hosts_are_not_rebuilt(h):
    h.put(DEVICE + "---" + HOSTS + "---" + BASIC
          + "---\napiVersion: r7s/v1\nkind: Config\nspec: {defaultHost: dev}\n")
    h.sync(3)
    assert h.backends["dev"].latest("amp").alive() and h.backend.instances == []
    assert sorted(h.made) == ["dev", "jalv"]  # once each, not every pass


def test_a_host_that_cant_start_fails_its_plugins(h):
    def broken(name, spec, res):
        from r7s.backend.base import BackendError
        raise BackendError("the carla driver isn't implemented yet")

    h.r._make_backend = broken
    h.put(DEVICE + "---" + BASIC)
    st = h.sync()
    assert h.rig_status()["plugins"]["amp"]["state"] != "Running"
    assert "host/jalv: the carla driver isn't implemented yet" in st["problems"]
    assert any(e.reason == "StartFailed" and "unavailable" in e.message for e in h.r.events)


CARLA = """
apiVersion: r7s/v1
kind: PluginHost
metadata: {name: carla}
spec: {driver: carla, display: auto}
"""


def carla_rig(ui="true", extra=""):
    return rig_doc(
        plugins=f"[{{id: amp, lv2: '{AMP}', host: carla, ui: {ui}}}, {{id: syn, lv2: '{SYNTH}', host: carla}}]",
        audio="[{from: 'syn:out_l', to: 'amp:in'}, {from: 'amp:out', to: 'scarlett:playback_l'}]",
        midi="[]",
    ) + extra


def window_events(h, pid="amp"):
    return [(e.reason, e.fields.get("by")) for e in h.r.events
            if e.object == f"plugin/{pid}" and e.reason.startswith("Window")]


def test_carla_port_names_are_mapped_from_symbols(h):
    h.put(DEVICE + "---" + CARLA + "---" + carla_rig())
    h.sync()
    st = h.rig_status()
    assert st["phase"] == "Ready", st
    conns = {c["from"]: (c["jackFrom"], c["jackTo"]) for c in st["connections"]}
    assert conns["syn:out_l"] == ("r7s-syn:Out L", "r7s-amp:In")
    assert ("r7s-syn:Out L", "r7s-amp:In") in h.graph.edges


def test_ui_true_opens_the_window_at_start_and_a_user_close_sticks(h):
    h.put(DEVICE + "---" + CARLA + "---" + carla_rig())
    h.sync()
    amp = h.backends["carla"].latest("amp")
    assert amp.window and amp.window_calls == [True]
    assert h.rig_status()["plugins"]["amp"]["window"] == "open"
    assert h.rig_status()["plugins"]["syn"]["window"] == "unsupported"  # synth has no UI
    amp.user_closes_window()
    h.sync(3)
    assert not amp.window and amp.window_calls == [True]  # not reopened
    assert h.rig_status()["plugins"]["amp"]["window"] == "closed"
    assert window_events(h) == [("WindowOpened", "r7s"), ("WindowClosed", "user")]


def test_ui_changes_are_applied_live_without_a_restart(h):
    h.put(DEVICE + "---" + CARLA + "---" + carla_rig())
    h.sync()
    amp = h.backends["carla"].latest("amp")
    amp.user_closes_window()
    h.put(carla_rig(ui="false"))
    h.sync()
    h.put(carla_rig(ui="true"))
    h.sync()
    assert h.backends["carla"].latest("amp") is amp and amp.alive()
    assert amp.window and amp.window_calls[-1] is True  # reopened by the spec change


def test_display_never_and_no_session(h):
    h.put(DEVICE + "---" + CARLA.replace("display: auto", "display: never") + "---" + carla_rig())
    h.sync()
    amp = h.backends["carla"].latest("amp")
    assert amp.window_calls == [] and h.rig_status()["plugins"]["amp"]["window"] == "unsupported"
    # display back to auto: applied live, no restart, window opens
    h.put(CARLA)
    h.sync()
    assert h.backends["carla"].latest("amp") is amp and amp.window
    # no graphical session: headless, one NoDisplay event
    h.put(CARLA.replace("name: carla", "name: carla2") + "---" + carla_rig().replace("host: carla", "host: carla2"))
    h.r._make_backend = lambda name, spec, res: h.backends.setdefault(name, _no_session(h))
    h.sync(3)
    assert sum(e.reason == "NoDisplay" for e in h.r.events) == 1


def _no_session(h):
    b = FakeBackend(h.world, h.graph, driver="carla")
    b.display_ok = False
    return b


def test_a_shared_host_crash_is_one_event_and_everything_restarts(h):
    h.put(DEVICE + "---" + CARLA.replace("display: auto", "display: auto, carla: {process: shared}") + "---" + carla_rig())
    h.sync()
    carla = h.backends["carla"]
    carla.crash_shared(-11)
    h.sync()
    crashes = [e for e in h.r.events if e.reason in ("HostCrashed", "Crashed")]
    assert [e.reason for e in crashes] == ["HostCrashed"] and crashes[0].fields["plugins"] == ["amp", "syn"]
    h.clock.t += 2
    h.sync()
    assert carla.latest("amp").alive() and carla.latest("syn").alive()


def test_a_dead_bridge_on_a_shared_host_restarts_only_that_plugin(h):
    h.put(DEVICE + "---" + CARLA.replace("display: auto", "display: auto, carla: {process: shared}") + "---" + carla_rig())
    h.sync()
    carla = h.backends["carla"]
    amp, syn = carla.latest("amp"), carla.latest("syn")
    amp.bridge_dies()  # its JACK client lingers, silent
    h.sync(1)
    assert amp.reaped and "r7s-amp:in" not in h.graph.ports()  # unloaded before the restart
    st = h.rig_status()["plugins"]["amp"]
    assert st["state"] == "CrashLoop" and "bridge stopped" in st["lastError"]
    crashes = [e for e in h.r.events if e.reason in ("HostCrashed", "Crashed")]
    assert len(crashes) == 1 and crashes[0].object == "plugin/amp" and "bridge stopped" in crashes[0].message
    h.clock.t += 2
    h.sync()
    assert carla.latest("amp") is not amp and carla.latest("amp").alive()
    assert carla.latest("syn") is syn and syn.alive()  # its neighbour never stopped
    assert h.rig_status()["plugins"]["amp"]["state"] == "Running"


def test_replacing_or_removing_a_host_closes_its_backend(h):
    h.put(DEVICE + "---" + CARLA + "---" + carla_rig())
    h.sync()
    h.put(CARLA.replace("display: auto", "display: auto, carla: {process: shared}"))
    h.sync()
    assert h.backends["carla"].closed == 1


def _request(h, plugin, open_, source="test"):
    """Serve a window request the way the API does: from another thread."""
    import threading
    out = {}
    t = threading.Thread(target=lambda: out.update(r=h.r.request_window(plugin, open_, source, timeout=5)))
    t.start()
    while not h.r._window_requests and t.is_alive():
        pass
    h.sync(1)
    t.join(5)
    return out["r"]


def test_window_requests_are_live_only(h):
    h.put(DEVICE + "---" + CARLA + "---" + carla_rig(ui="false"))
    h.sync()
    amp = h.backends["carla"].latest("amp")
    assert _request(h, "amp", True, "tray") == (200, {"plugin": "amp", "window": "open", "changed": True})
    assert amp.window and ("WindowOpened", "tray") in window_events(h)
    assert _request(h, "amp", True)[1]["changed"] is False
    h.sync(3)
    assert amp.window  # the spec says ui: false, but a request is like a knob: it sticks
    assert _request(h, "amp", False)[0] == 200 and not amp.window
    # an apply that changes ui still applies, as with any spec change
    h.put(carla_rig(ui="true"))
    h.sync()
    assert amp.window and h.backends["carla"].latest("amp") is amp


def test_window_requests_that_cant_be_served(h):
    h.put(DEVICE + "---" + CARLA + "---" + carla_rig().replace(", host: carla}]", "}]"))  # syn on jalv
    h.sync()
    code, resp = _request(h, "syn", True)
    assert code == 409 and "host jalv (jalv) can't show plugin windows" in resp["error"]
    assert h.rig_status()["plugins"]["syn"]["windowNote"] == "host jalv (jalv) can't show plugin windows"
    assert _request(h, "nope", True)[0] == 404
    h.put(CARLA.replace("display: auto", "display: never"))
    h.sync()
    code, resp = _request(h, "amp", True)
    assert code == 409 and "display: never" in resp["error"]


def test_vst3_plugins_run_on_carla(h, tmp_path, monkeypatch):
    from .test_vst3 import VERB  # noqa: PLC0415

    bundle = tmp_path / "vst3" / "ZamVerb.vst3"
    bundle.mkdir(parents=True)
    monkeypatch.setenv("VST3_PATH", str(bundle.parent))
    h.world.vst3_probe = lambda b: VERB
    h.put(DEVICE + "---" + CARLA + "---" + rig_doc(
        plugins=f"[{{id: syn, lv2: '{SYNTH}', host: carla}}, "
                "{id: verb, vst3: ZamVerb, host: carla, ui: true, parameters: {wet_dry: 0.25}}]",
        audio="[{from: 'syn:out_l', to: 'verb:input_1'}, {from: 'verb:output_1', to: 'scarlett:playback_l'}]"))
    h.sync()
    st = h.rig_status()
    assert st["phase"] == "Ready", st
    verb = h.backends["carla"].latest("verb")
    assert verb.spec.format == "vst3" and verb.spec.uri == str(bundle.resolve())
    assert verb.params == {"wet_dry": 0.25} and verb.window  # defaults aren't sent at start
    assert ("r7s-syn:Out L", "r7s-verb:input_1") in h.graph.edges
