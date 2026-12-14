"""Device presets: a rig picks a hardware synth's sound (docs/DESIGN.md, Device presets)."""

import pytest

from r7s.app_midi import PRESET_PORT, AppMidi
from r7s.hw.alsa import list_cards
from r7s.validate import validate_hardware, validate_structure

from . import sysfake
from .conftest import parse
from .test_apps import SendingSeqPorts
from .test_midi_hw import seq
from .test_reconciler import Rig

SYNTH = """
apiVersion: r7s/v1
kind: Device
metadata: {name: synth}
spec:
  usb: "09e8:0031"
  presets:
    glass: {program: 21}
    dark: {program: 21, cc: {74: 40}}
  presetDelay: 1
---
apiVersion: r7s/v1
kind: ActiveRig
metadata: {name: current}
spec: {rig: r}
"""


def rig(preset="glass", device="synth"):
    return f"""
apiVersion: r7s/v1
kind: Rig
metadata: {{name: r}}
spec:
  devices:
    - {{device: {device}, preset: {preset}}}
"""


@pytest.fixture
def h(tmp_path):
    h = Rig(tmp_path / "state")
    sysfake.card(tmp_path / "sys", 1, "Synth", "usb", "09e8", "0031")
    h.sys = tmp_path / "sys"
    h.cards = list_cards(h.sys)
    h.seq = [seq(20, 0, "Synth MIDI 1", 1), seq(20, 1, "Synth MIDI 2 (DIN thru)", 1)]
    h.ports = SendingSeqPorts()
    h.r.app_midi = AppMidi(lambda: h.ports)
    return h


def presets(h):
    return h.rig_status()["devicePresets"]


def test_a_rigs_device_preset_is_sent_once_after_the_delay(h):
    h.put(SYNTH + "---" + rig())
    h.sync()
    assert presets(h)["synth"] == {"preset": "glass", "state": "Waiting", "reason": "giving it 1 s to start up"}
    assert h.ports.sent == []
    h.clock.t += 1.1
    h.sync()
    # to the first MIDI input only (not the DIN thru), from r7s's preset port
    assert h.ports.sent == [(PRESET_PORT, (20, 0), (bytes([0xC0, 21]),))]
    # subscribed too: a hardware port only opens its device while something is
    assert (h.ports.ports[PRESET_PORT], (20, 0)) in h.ports.links
    assert presets(h)["synth"] == {"preset": "glass", "state": "Sent", "reason": None}
    assert any(e.reason == "PresetLoaded" and e.object == "device/synth" and "program 21" in e.message
               for e in h.r.events)
    h.clock.t += 60
    h.sync(3)
    assert len(h.ports.sent) == 1  # once per appearance: tweaks on the synth stand


def test_replugging_sends_it_again_and_changing_it_sends_at_once(h):
    h.put(SYNTH + "---" + rig())
    h.sync()
    h.clock.t += 1.1
    h.sync()
    assert len(h.ports.sent) == 1
    h.cards, h.seq = [], []  # unplugged
    h.sync()
    assert presets(h)["synth"]["state"] == "Waiting" and "not connected" in presets(h)["synth"]["reason"]
    h.cards, h.seq = list_cards(h.sys), [seq(24, 0, "Synth MIDI 1", 1)]  # back, at a new address
    h.sync()
    assert len(h.ports.sent) == 1  # it gets its start-up time first
    h.clock.t += 1.1
    h.sync()
    assert h.ports.sent[-1][1] == (24, 0) and len(h.ports.sent) == 2
    h.put(rig("dark"))  # an apply that changes the preset: no delay, it's been there a while
    h.sync()
    assert h.ports.sent[-1][2] == (bytes([0xC0, 21]), bytes([0xB0, 74, 40]))
    assert presets(h)["synth"]["preset"] == "dark"


def test_a_device_without_a_midi_input_waits_and_says_why(h):
    h.seq = [seq(20, 0, "Synth MIDI 1", 1, sink=False)]
    h.put(SYNTH + "---" + rig())
    h.sync()
    h.clock.t += 5
    h.sync()
    assert h.ports.sent == [] and "has no MIDI input" in presets(h)["synth"]["reason"]


def test_no_rig_no_presets(h):
    h.put(SYNTH)
    h.sync()
    assert h.ports.sent == [] and h.r.device_presets == {}


def test_validation():
    def errors(doc):
        return [d.message for d in validate_structure(parse(doc), strict_refs=True) if d.severity == "error"]

    assert errors(SYNTH + "---" + rig()) == []
    assert any("Device 'synth' has no preset 'glas'; it has: glass, dark" in m for m in errors(SYNTH + "---" + rig("glas")))
    assert any("no Device named 'synht'" in m for m in errors(SYNTH + "---" + rig(device="synht")))
    twice = rig().replace("    - {device: synth, preset: glass}", "    - {device: synth, preset: glass}\n"
                                                                    "    - {device: synth, preset: dark}")
    assert any("each device can be listed once: synth" in d.message for d in parse(SYNTH + "---" + twice).report.diagnostics)
    no_args = SYNTH.replace("glass: {program: 21}", "glass: {program: 21, args: [x]}")
    assert any(d.path[-1] == "args" and "unknown field" in d.message for d in parse(no_args).report.diagnostics)
    empty = SYNTH.replace("glass: {program: 21}", "glass: {channel: 2}")
    assert any("needs at least one of 'program', 'bank', 'cc' or 'midi'" in d.message
               for d in parse(empty).report.diagnostics)


def test_live_validation_warns_when_the_device_has_no_midi_input(h):
    from r7s.hw.inventory import Hardware  # noqa: PLC0415
    from r7s.hw.pipewire import HwGraph  # noqa: PLC0415

    docs = parse(SYNTH + "---" + rig())
    hw = Hardware(HwGraph.from_dump([]), h.cards, [seq(20, 0, "Synth MIDI 1", 1, sink=False)])
    assert any("has no MIDI input to send its preset to" in d.message for d in validate_hardware(docs, docs, hw))
    hw = Hardware(HwGraph.from_dump([]), h.cards, h.seq)
    assert validate_hardware(docs, docs, hw) == []
