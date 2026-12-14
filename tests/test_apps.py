import sys
import threading

import pytest

from r7s.app_midi import AppMidi
from r7s.apps import app_plugin, expand, midi_port_name
from r7s.backend.app import AppBackend, app_env, pipewire_alsa_props
from r7s.backend.base import InstanceSpec
from r7s.hw.alsa import list_cards
from r7s.schema import AppSpec
from r7s.validate import validate_environment, validate_structure

from . import sysfake
from .conftest import parse
from .test_midi_cc import MIDIMIX
from .test_midi_hw import seq
from .test_reconciler import AMP, DEVICE, Rig, rig_doc

APP = """
apiVersion: r7s/v1
kind: App
metadata: {name: fm1}
spec:
  command: [fm1-live, --fwsc, ~/fw.fwsc, --midi, "{midi}", --flash, "{state}/flash.bin"]
  audio: {outputs: [output_FL, output_FR]}
  midi: {}
"""


def app_rig(ui="true", midi="[{from: 'midimix:midi_capture', to: 'fm1:midi_in'}]"):
    return rig_doc(plugins=f"[{{id: fm1, app: fm1, ui: {ui}}}, {{id: amp, lv2: '{AMP}'}}]",
                   audio="[{from: 'fm1:output_FL', to: 'amp:in'}]", midi=midi)


class FakeSeqPorts:
    """r7s's port per app, the app's input (what reads ours), and links."""

    def __init__(self):
        self.ports: dict[str, tuple[int, int]] = {}
        self.readers_of: dict[tuple[int, int], list] = {}
        self.links: set = set()
        self.own_inputs: dict[int, list] = {}  # pid -> input ports its clients have
        self.locked: set = set()  # ports others can't subscribe into (no SUBS_WRITE)

    def create(self, name):
        addr = (128, len(self.ports))
        self.ports[name] = addr
        return addr

    def remove(self, name):
        self.ports.pop(name, None)

    def readers(self, addr):
        return self.readers_of.get(addr, []) + [d for s, d in self.links if s == addr]

    def inputs_of(self, pid):
        return self.own_inputs.get(pid, [])

    def link(self, src, dst):
        if dst in self.locked:
            raise PermissionError("Operation not permitted")
        self.links.add((src, dst))

    def unlink(self, src, dst):
        self.links.discard((src, dst))

    def close(self):
        pass


@pytest.fixture
def h(tmp_path):
    h = Rig(tmp_path / "state")
    sysfake.card(tmp_path / "sys", 1, "MIDImix", "usb", "09e8", "0031")
    h.cards = list_cards(tmp_path / "sys")
    h.seq = [seq(20, 0, "MIDI Mix MIDI 1", 1)]
    h.ports = FakeSeqPorts()
    h.r.app_midi = AppMidi(lambda: h.ports)
    spec = AppSpec.model_validate(parse(APP).resources[0].raw["spec"])
    h.world.plugins["app:fm1"] = app_plugin("fm1", spec)  # the fake backend's ports
    return h


def plugins(h):
    return h.rig_status()["plugins"]


def test_an_app_runs_with_the_rig_and_is_wired_like_a_plugin(h):
    h.put(DEVICE + "---" + MIDIMIX + "---" + APP + "---" + app_rig())
    h.sync()
    fm1 = h.backends["app"].latest("fm1")
    assert fm1.spec.format == "app" and fm1.spec.host == "app" and fm1.spec.midi
    assert ("r7s-fm1:output_FL", "r7s-amp:in") in h.graph.edges
    assert plugins(h)["fm1"]["state"] == "Running" and plugins(h)["fm1"]["window"] == "open"
    # MIDI: r7s made its port; once the program subscribes to it, sources go straight in
    assert midi_port_name("fm1") in h.ports.ports
    conn = next(c for c in h.rig_status()["connections"] if c["to"] == "fm1:midi_in")
    assert conn["state"] == "Pending" and "waiting for the app" in conn["reason"]
    h.ports.readers_of[h.ports.ports[midi_port_name("fm1")]] = [(129, 0)]  # fm1-live subscribed
    h.sync(1)
    assert ((20, 0), (129, 0)) in h.ports.links
    conn = next(c for c in h.rig_status()["connections"] if c["to"] == "fm1:midi_in")
    assert conn["state"] == "Connected" and h.rig_status()["phase"] == "Ready"


def test_closing_an_apps_window_is_not_a_crash(h):
    h.put(DEVICE + "---" + MIDIMIX + "---" + APP + "---" + app_rig(midi="[]"))
    h.sync()
    h.backends["app"].latest("fm1").user_closes_app()
    h.sync()
    h.clock.t += 120  # long past any crash backoff
    h.sync(3)
    st = plugins(h)["fm1"]
    assert st["state"] == "Closed" and st["window"] == "closed" and st["restarts"] == 0
    assert len(h.backends["app"].instances) == 1  # not restarted
    assert h.rig_status()["phase"] == "Ready"
    conn = next(c for c in h.rig_status()["connections"] if c["from"] == "fm1:output_FL")
    assert conn["state"] == "Pending" and conn["reason"] == "app closed"
    assert any(e.reason == "WindowClosed" and e.fields.get("by") == "user" for e in h.r.events)
    # a crash is different: restarted
    _request(h, "fm1", True)
    h.sync(2)
    h.backends["app"].latest("fm1").crash(rc=1)
    h.sync()
    assert any(e.reason == "Crashed" for e in h.r.events)


def _request(h, plugin, open_):
    out = {}
    t = threading.Thread(target=lambda: out.update(r=h.r.request_window(plugin, open_, "tray", timeout=5)))
    t.start()
    while not h.r._window_requests and t.is_alive():
        pass
    h.sync(1)
    t.join(5)
    return out["r"]


def test_the_tray_starts_and_closes_apps(h):
    h.put(DEVICE + "---" + MIDIMIX + "---" + APP + "---" + app_rig(ui="false", midi="[]"))
    h.sync()
    assert plugins(h)["fm1"]["state"] == "Closed"
    assert not h.backends["app"].instances  # ui: false: not started
    code, resp = _request(h, "fm1", True)
    assert code == 200 and resp["changed"]
    h.sync(2)
    assert plugins(h)["fm1"]["state"] == "Running"
    # while it runs, the tray hides and shows its window: same process, still playing
    code, resp = _request(h, "fm1", False)
    assert code == 200 and resp["window"] == "closed"
    h.sync(2)
    assert plugins(h)["fm1"]["state"] == "Running" and plugins(h)["fm1"]["window"] == "closed"
    code, resp = _request(h, "fm1", True)
    assert code == 200 and resp["window"] == "open"
    h.sync(2)
    assert plugins(h)["fm1"]["window"] == "open" and len(h.backends["app"].instances) == 1
    # once the user quits it, the tray starts it again
    h.backends["app"].latest("fm1").user_closes_app()
    h.sync(2)
    assert plugins(h)["fm1"]["state"] == "Closed"
    _request(h, "fm1", True)
    h.sync(2)
    assert plugins(h)["fm1"]["state"] == "Running" and len(h.backends["app"].instances) == 2
    # an apply that changes ui follows the spec again
    h.put(app_rig(ui="true", midi="[]"))
    h.sync(2)
    assert plugins(h)["fm1"]["state"] == "Running"
    h.put(app_rig(ui="false", midi="[]"))
    h.sync(2)
    assert plugins(h)["fm1"]["state"] == "Closed"


def test_validation_of_apps(tmp_path):
    rig = rig_doc(plugins="[{id: fm1, app: fm2}, {id: amp, lv2: 'x'}]",
                  midi="[{from: 'amp:midi_out', to: 'fm1:midi_in'}]")
    msgs = [d.message for d in validate_structure(parse(APP + "---" + rig), strict_refs=True)]
    assert any("no App named 'fm2'; did you mean 'fm1'?" in m for m in msgs)
    assert any("its MIDI comes from Devices" in m for m in msgs)
    host = "apiVersion: r7s/v1\nkind: PluginHost\nmetadata: {name: app}\nspec: {driver: jalv}\n"
    assert any("kind: App, not a PluginHost" in d.message for d in validate_structure(parse(host)))
    prog = tmp_path / "prog"
    prog.write_text("#!/bin/sh\n")
    ok = APP.replace("fm1-live", str(prog))
    errs = [d.message for d in validate_environment(parse(ok), None) if d.severity != "info"]
    assert errs == [f"{prog} isn't executable"]
    prog.chmod(0o755)
    nomidi = ok.replace('--midi, "{midi}", ', "")
    warns = [d.message for d in validate_environment(parse(nomidi), None)]
    assert any("doesn't pass {midi}" in m for m in warns)


def test_templates_and_audio_naming(tmp_path):
    import os  # noqa: PLC0415

    assert expand(["~/x", "--midi", "{midi}", "{state}/f.bin", "{client}"], "fm1", tmp_path) == [
        os.path.expanduser("~/x"), "--midi", "r7s-fm1 midi", f"{tmp_path}/f.bin", "r7s-fm1"]
    props = pipewire_alsa_props("r7s-fm1")
    assert 'node.name = "r7s-fm1"' in props and "node.autoconnect = false" in props


def test_the_backend_closes_windows_before_signals(tmp_path):
    """A real program: it saves on SIGTERM-free exit when its 'window' is
    closed; here the closer stands in for X11 and the program exits 0."""
    marker = tmp_path / "closed"
    script = tmp_path / "app.py"
    script.write_text("import signal, sys, time\n"
                      "signal.signal(signal.SIGUSR1, lambda *a: (open(sys.argv[1], 'w').write('saved'), sys.exit(0)))\n"
                      "print('ready', flush=True)\n"
                      "while True: time.sleep(0.05)\n")
    import os
    import signal as sig
    import time

    asked = []

    def closer(pid):
        asked.append(pid)
        os.kill(pid, sig.SIGUSR1)  # "the window manager asked it to close"
        return 1

    b = AppBackend(tmp_path / "apps", env=dict(os.environ), closer=closer)
    spec = InstanceSpec("prog", "app:prog", host="app", format="app",
                        command=(sys.executable, str(script), "{state}/closed"), stop_timeout=5)
    inst = b.start(spec, {})
    end = time.monotonic() + 5
    while not inst.output_tail() and time.monotonic() < end:
        time.sleep(0.02)
    assert inst.alive() and inst.output_tail() == ["ready"]
    inst.stop()
    assert asked == [inst.pid] and inst.exit_code() == 0
    assert (tmp_path / "apps" / "prog" / "closed").read_text() == "saved"  # {state}: the app's own folder
    assert not marker.exists()


PRESET_APP = APP + """  presets:
    vowels: {program: 8}
    dark: {channel: 2, bank: 130, program: 8, cc: {74: 40}, midi: ["F0 7D 01 F7"]}
    dx7: {args: [--syx, ~/dx7.syx]}
  presetDelay: 1
"""


ACTIVE = "\napiVersion: r7s/v1\nkind: ActiveRig\nmetadata: {name: current}\nspec: {rig: r}\n"


def preset_rig(preset):
    return rig_doc(plugins=f"[{{id: fm1, app: fm1, preset: {preset}}}]", midi="[]")


class SendingSeqPorts(FakeSeqPorts):
    def __init__(self):
        super().__init__()
        self.sent: list[tuple[str, tuple[bytes, ...]]] = []

    def send(self, name, dest, messages):
        self.sent.append((name, dest, messages))


def test_preset_messages():
    from r7s.apps import preset_messages  # noqa: PLC0415

    spec = AppSpec.model_validate(parse(PRESET_APP).resources[0].raw["spec"])
    assert preset_messages(spec.presets["vowels"]) == (bytes([0xC0, 8]),)
    assert preset_messages(spec.presets["dark"]) == (
        bytes([0xB1, 0, 1]), bytes([0xB1, 32, 2]), bytes([0xC1, 8]), bytes([0xB1, 74, 40]),
        bytes([0xF0, 0x7D, 0x01, 0xF7]))


def test_preset_schema_errors():
    bad = {"no midi": APP.replace("  midi: {}\n", "") + "  presets: {v: {program: 8}}\n",
           "empty": APP + "  presets: {v: {channel: 2}}\n",
           "hex": APP + "  presets: {v: {midi: ['zz']}}\n",
           "status": APP + "  presets: {v: {midi: ['4A 28']}}\n"}
    msgs = {what: [d.message for d in parse(doc).report.diagnostics if d.severity == "error"]
            for what, doc in bad.items()}
    assert all(msgs.values()), msgs
    assert any("needs 'midi:'" in m for m in msgs["no midi"])
    assert any("doesn't start with a MIDI status byte" in m for m in msgs["status"])


def test_unknown_preset_is_an_error():
    msgs = [d.message for d in validate_environment(parse(PRESET_APP + "---" + preset_rig("vowles")), None)]
    assert any("App 'fm1' has no preset 'vowles'; did you mean 'vowels'?" in m for m in msgs)


def test_app_presets_are_sent_after_boot_once_per_start_and_live_on_change(h):
    h.ports = SendingSeqPorts()
    h.r.app_midi = AppMidi(lambda: h.ports)
    h.put(DEVICE + "---" + ACTIVE + "---" + PRESET_APP + "---" + preset_rig("vowels"))
    h.sync()
    assert plugins(h)["fm1"]["preset"] == {"name": "vowels", "state": "Pending",
                                           "reason": "waiting for the app to open its MIDI input"}
    assert h.rig_status()["phase"] != "Ready"
    h.ports.readers_of[h.ports.ports[midi_port_name("fm1")]] = [(129, 0)]  # it opened its input
    h.sync(1)
    assert plugins(h)["fm1"]["preset"]["reason"] == "waiting for the app to start up" and h.ports.sent == []
    h.clock.t += 1.1
    h.sync(2)
    assert h.ports.sent == [(midi_port_name("fm1"), (129, 0), (bytes([0xC0, 8]),))]
    assert plugins(h)["fm1"]["preset"]["state"] == "Sent" and h.rig_status()["phase"] == "Ready"
    assert any(e.reason == "PresetLoaded" and "program 8" in e.message for e in h.r.events)
    # hiding and showing don't resend
    _request(h, "fm1", False)
    _request(h, "fm1", True)
    h.sync(2)
    assert len(h.ports.sent) == 1
    # an apply that changes the preset sends it live: same process
    h.put(preset_rig("dark"))
    h.sync(2)
    assert len(h.backends["app"].instances) == 1 and h.ports.sent[-1][2][2] == bytes([0xC1, 8])
    # a restart sends it again, after the delay
    h.backends["app"].latest("fm1").crash(rc=1)
    h.sync(1)  # seen as a crash; restart after a backoff
    h.clock.t += 60
    h.sync(2)
    assert len(h.backends["app"].instances) == 2
    h.ports.readers_of[h.ports.ports[midi_port_name("fm1")]] = [(130, 0)]  # the new run's input
    h.sync(1)
    h.clock.t += 1.1
    h.sync(2)
    assert len(h.ports.sent) == 3


def test_preset_args_change_the_command(h):
    h.put(DEVICE + "---" + ACTIVE + "---" + PRESET_APP + "---" + preset_rig("dx7"))
    h.sync()
    fm1 = h.backends["app"].latest("fm1")
    assert fm1.spec.command[-2:] == ("--syx", "~/dx7.syx")
    assert "preset" not in plugins(h)["fm1"]  # nothing to send over MIDI


def test_apps_that_open_their_own_midi_inputs(h):
    """Like Helm: it ignores r7s's port and subscribes to every source
    itself, with input ports nobody else may subscribe into."""
    h.ports = SendingSeqPorts()
    h.r.app_midi = AppMidi(lambda: h.ports)
    h.put(DEVICE + "---" + MIDIMIX + "---" + PRESET_APP + "---" + app_rig(midi="[{from: 'midimix:midi_capture', to: 'fm1:midi_in'}]").replace("{id: fm1, app: fm1, ui: true}", "{id: fm1, app: fm1, preset: vowels}"))
    h.sync()
    fm1 = h.backends["app"].latest("fm1")
    helm_in = (131, 0)
    h.ports.own_inputs[fm1.pid] = [helm_in]
    h.ports.locked.add(helm_in)
    h.sync(1)
    conn = next(c for c in h.rig_status()["connections"] if c["to"] == "fm1:midi_in")
    assert conn["state"] == "Pending" and "picks its own MIDI inputs" in conn["reason"]
    h.ports.readers_of[(20, 0)] = [helm_in]  # it listens to the MIDImix itself
    h.clock.t += 1.1
    h.sync(2)
    conn = next(c for c in h.rig_status()["connections"] if c["to"] == "fm1:midi_in")
    assert conn["state"] == "Connected" and ((20, 0), helm_in) not in h.ports.links  # not doubled
    assert h.ports.sent == [(midi_port_name("fm1"), helm_in, (bytes([0xC0, 8]),))]  # straight to its port


def test_apps_dont_inherit_r7sds_pipewire_jack():
    env = app_env({"LD_LIBRARY_PATH": "/usr/${LIB}/pipewire-0.3/jack:/opt/lib", "R7S_NO_REEXEC": "1", "HOME": "/h"},
                  {"FOO": "1"}, "r7s-helm")
    assert env["LD_LIBRARY_PATH"] == "/opt/lib" and "R7S_NO_REEXEC" not in env
    assert env["FOO"] == "1" and 'node.name = "r7s-helm"' in env["PIPEWIRE_ALSA"]
    assert "LD_LIBRARY_PATH" not in app_env({"LD_LIBRARY_PATH": "/usr/${LIB}/pipewire-0.3/jack"}, {}, "c")
