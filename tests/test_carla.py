import os
import sys
import time
from pathlib import Path

import pytest

from r7s.backend.base import BackendError, InstanceSpec
from r7s.backend.carla import CarlaBackend
from r7s.hosts import jack_port_name
from r7s.lv2.world import PluginWorld
from r7s.validate import validate_environment, validate_structure

from .conftest import LV2_DIR, parse, rig

FAKE = [sys.executable, str(Path(__file__).with_name("carlafake.py"))]


def backend(process="shared", **kw) -> CarlaBackend:
    return CarlaBackend("carla", process, ["/lv2"], command=FAKE, env=dict(os.environ, **kw.pop("env", {})), **kw)


def wait_for(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_shared_plugins_live_in_one_helper():
    b = backend()
    a = b.start(InstanceSpec("a", "urn:a", host="carla"), {"gain": 1.0})
    c = b.start(InstanceSpec("c", "urn:c", host="carla"), {})
    assert a.pid == c.pid and a.shared and a.has_window
    a.stop()
    assert not a.alive() and c.alive()
    b.close()
    assert wait_for(lambda: not c.alive())


def test_per_plugin_helpers_are_separate():
    b = backend("perPlugin")
    a = b.start(InstanceSpec("a", "urn:a", host="carla"), {})
    c = b.start(InstanceSpec("c", "urn:c", host="carla"), {})
    assert a.pid != c.pid and not a.shared
    a.stop()
    assert not a.alive() and c.alive()
    c.stop()


def test_windows_plugins_get_a_helper_of_their_own_on_a_shared_host():
    b = backend()
    a = b.start(InstanceSpec("a", "urn:a", host="carla"), {})
    c = b.start(InstanceSpec("c", "urn:c", host="carla"), {})
    w = b.start(InstanceSpec("w", "/x/Ferric.dll", host="carla", format="vst2", platform="win32"), {})
    w64 = b.start(InstanceSpec("w64", "/x/Verb.vst3", host="carla", format="vst3", platform="win64"), {})
    assert a.pid == c.pid and a.shared
    assert len({a.pid, w.pid, w64.pid}) == 3 and not w.shared and not w64.shared
    assert b.info()["helpers"] == sorted({a.pid, w.pid, w64.pid})
    # each helper its own JACK client name, or PipeWire prefixes the plugins' client names
    assert {b._helper_env(None)["R7S_CARLA_CLIENT"], b._helper_env(w.spec)["R7S_CARLA_CLIENT"]} == \
        {"r7s-host-carla", "r7s-host-carla-w"}
    w.helper.proc.kill()  # the crash Carla's bridge code can have: only that plugin goes
    assert wait_for(lambda: not w.alive())
    assert a.alive() and c.alive() and w64.alive()
    w64.stop()
    assert not w64.alive() and a.alive()
    b.close()
    assert wait_for(lambda: not a.alive())


def test_a_failed_load_and_a_failed_start_are_backend_errors():
    b = backend()
    with pytest.raises(BackendError, match="cannot load urn:fail"):
        b.start(InstanceSpec("x", "urn:fail", host="carla"), {})
    assert b.start(InstanceSpec("y", "urn:y", host="carla"), {}).alive()  # the helper survives
    b.close()
    broken = backend(env={"R7S_FAKE_FATAL": "1"})
    with pytest.raises(BackendError, match="no JACK"):
        broken.start(InstanceSpec("z", "urn:z", host="carla"), {})


def test_windows_and_a_user_close():
    woke = []
    b = backend()
    b.on_change = lambda: woke.append(1)
    a = b.start(InstanceSpec("a", "urn:a", host="carla"), {})
    a.set_window(True)
    assert a.window and wait_for(lambda: woke)
    assert a.take_events() == []  # it opened because r7s asked: not news
    a.set_param("_close_window", 0)  # the fake's hook: the user clicks ×
    assert wait_for(lambda: not a.window)
    assert a.take_events() == [{"kind": "window", "open": False, "by": "user"}]
    b.close()


def test_a_dead_shared_helper_takes_every_plugin_and_the_next_start_respawns():
    b = backend()
    a = b.start(InstanceSpec("a", "urn:a", host="carla"), {})
    c = b.start(InstanceSpec("c", "urn:c", host="carla"), {})
    old = a.pid
    a.helper.proc.kill()
    assert wait_for(lambda: not a.alive() and not c.alive())
    assert a.exit_code() is not None
    a2 = b.start(InstanceSpec("a", "urn:a", host="carla"), {})
    assert a2.alive() and a2.pid != old
    assert any("noise from Carla" in line for line in a2.output_tail())
    b.close()


@pytest.mark.parametrize("process", ["shared", "perPlugin"])
def test_a_dead_bridge_is_a_dead_plugin_and_reaping_frees_it(process):
    """The helper outlives a dead bridge; r7s must notice, and unload it."""
    woke = []
    b = backend(process)
    b.on_change = lambda: woke.append(1)
    a = b.start(InstanceSpec("a", "urn:a", host="carla"), {})
    c = b.start(InstanceSpec("c", "urn:c", host="carla"), {})
    a.set_param("_bridge_dies", 0)
    assert wait_for(lambda: not a.alive()) and woke
    assert a.helper.alive() and a.exit_code() is None and "bridge stopped" in a.death
    assert c.alive()  # its neighbour is fine
    a.reap()
    if process == "shared":
        assert a.helper.alive() and c.alive()  # unloaded from the shared helper
    else:
        assert wait_for(lambda: not a.helper.alive())  # its own helper ended
    a2 = b.start(InstanceSpec("a", "urn:a", host="carla"), {})
    assert a2.alive() and a2.death is None
    b.close()


def test_bundles_go_on_the_helpers_lv2_path(tmp_path):
    b = CarlaBackend("carla", "perPlugin", ["/lv2"], bundles=[str(tmp_path / "x.lv2")], command=FAKE)
    inst = b.start(InstanceSpec("a", "urn:a", host="carla", bundle=str(tmp_path / "own" / "y.lv2")), {})
    env = b._helper_env(inst.spec)["LV2_PATH"].split(":")
    assert env == [str(tmp_path / "own"), str(tmp_path), "/lv2"]
    inst.stop()


def test_display_never_and_always():
    assert not CarlaBackend("c", "shared", [], display="never", command=FAKE, env={"DISPLAY": ":0"}).can_show_windows()
    assert CarlaBackend("c", "shared", [], command=FAKE, env={"DISPLAY": ":0"}).can_show_windows()
    b = CarlaBackend("c", "shared", [], display="always", command=FAKE, env={})
    assert not b.can_show_windows() and any("display: always" in p for p in b.problems())


# --- port names and validation ------------------------------------------------

WORLD = PluginWorld.load([LV2_DIR], cache_dir=False)
CARLA_HOST = "apiVersion: r7s/v1\nkind: PluginHost\nmetadata: {name: carla}\nspec: {driver: carla}\n---\n"


def test_carla_port_names():
    synth = WORLD.get("urn:r7s:test:synth")
    names = {p.symbol: jack_port_name("carla", synth, p) for p in synth.ports}
    assert names["midi_in"] == "events-in" and names["out_l"] == "Out L"
    assert {p.symbol: jack_port_name("jalv", synth, p) for p in synth.ports}["midi_in"] == "midi_in"


def test_carla_hosts_load_lv2_with_windows_and_presets():
    text = CARLA_HOST + rig(plugins="- {id: amp, lv2: urn:r7s:test:amp, host: carla, ui: true, preset: Crunch}")
    r = parse(text)
    assert [d for d in validate_structure(r) if d.severity != "info"] == []
    clap = CARLA_HOST + rig(plugins="- {id: v, clap: /usr/lib/clap/X.clap, host: carla}")
    assert any("can't load clap" in d.message for d in validate_structure(parse(clap)))
    vst = rig(plugins="- {id: v, vst3: ZamVerb}")  # on the built-in jalv host
    assert any("can't load vst3" in d.message and "driver: carla can" in d.message
               for d in validate_structure(parse(vst)))


def test_ui_on_a_plugin_without_a_window_warns_on_carla():
    r = parse(CARLA_HOST + rig(plugins="- {id: s, lv2: urn:r7s:test:synth, host: carla, ui: true}"))
    ws = [d.message for d in validate_environment(r, WORLD) if d.severity == "warning"]
    assert any("has no native window" in m for m in ws)


def test_colliding_port_names_are_rejected_on_carla(monkeypatch):
    synth = WORLD.get("urn:r7s:test:synth")
    out_r = synth.port("out_r")
    monkeypatch.setattr(out_r, "name", "Out L")
    r = parse(CARLA_HOST + rig(plugins="- {id: s, lv2: urn:r7s:test:synth, host: carla}"))
    errs = [d.message for d in validate_environment(r, WORLD) if d.severity == "error"]
    assert any("would both be named 'Out L' in Carla" in m for m in errs)
    # the same plugin is fine on jalv, which names ports by symbol
    r = parse(rig(plugins="- {id: s, lv2: urn:r7s:test:synth}"))
    assert [d for d in validate_environment(r, WORLD) if d.severity == "error"] == []


def test_carla_helpers_turn_off_the_osc_network_server():
    """Carla's OSC server is on by default and listens on every interface."""
    import types  # noqa: PLC0415

    from r7s.backend.carla_host import _no_network  # noqa: PLC0415

    cb = types.SimpleNamespace(ENGINE_OPTION_OSC_ENABLED=15, ENGINE_OPTION_OSC_PORT_TCP=16,
                               ENGINE_OPTION_OSC_PORT_UDP=17)
    calls = []
    host = types.SimpleNamespace(set_engine_option=lambda opt, value, s: calls.append((opt, value)))
    _no_network(cb, host)
    assert calls == [(15, 0), (16, -1), (17, -1)]
    # and both engines call it before starting
    src = open(_no_network.__code__.co_filename).read()
    for engine in ('engine_init("Dummy"', 'engine_init("JACK"'):
        before = src[:src.index(engine)].rsplit("def ", 1)[1]
        assert "_no_network(cb, host)" in before, engine
