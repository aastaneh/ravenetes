import struct
import threading

import pytest

from r7s import vstpreset
from r7s.vstpreset import PresetError, VstPreset

from .conftest import parse, rig
from .test_vst3 import CARLA, VERB, vst3_dir, world  # noqa: F401 (fixture)

# ZamVerb.vst3's real component state, as Carla 2.5 (JUCE) encoded it.
ZAMVERB_JUCE = ("94.e8EYvY1WvI2amIWXs80W..C.e8EYvY1WvElbg0VYzUlby8kXkcVZt80W.zVXyQWYxA.L.bWYzQlb4APMv.fbu8Va..C."
                "e8EYvY1WvElbg0VYzUlby8UYtQ1WeAf+..")
VERB_ID = "2046504473616C634252565A00000000"


def test_juce_base64_round_trips_real_state():
    data = vstpreset.juce_b64decode(ZAMVERB_JUCE)
    assert len(data) == 94
    assert vstpreset.juce_b64encode(data) == ZAMVERB_JUCE
    for raw in (b"", b"\x00", b"\xff\x01", bytes(range(256))):
        assert vstpreset.juce_b64decode(vstpreset.juce_b64encode(raw)) == raw
    with pytest.raises(PresetError):
        vstpreset.juce_b64decode("10.AB")  # cut short


def test_vstpreset_files_round_trip_and_match_the_sdk_layout(tmp_path):
    p = VstPreset(VERB_ID.lower(), b"component", b"controller")
    data = vstpreset.build(p)
    assert data[:4] == b"VST3" and data[8:40] == VERB_ID.encode()
    (list_at,) = struct.unpack_from("<q", data, 40)
    assert data[list_at:list_at + 4] == b"List" and data[48:57] == b"component"
    back = vstpreset.parse(data)
    assert back == VstPreset(VERB_ID, b"component", b"controller")
    vstpreset.write(tmp_path / "a" / "x.vstpreset", VstPreset(VERB_ID, b"only comp"))
    assert vstpreset.read(tmp_path / "a" / "x.vstpreset").controller is None
    for bad in (b"", b"VST2" + data[4:], data[:list_at]):
        with pytest.raises(PresetError):
            vstpreset.parse(bad)


def test_carlas_form_round_trips():
    p = VstPreset(VERB_ID, vstpreset.juce_b64decode(ZAMVERB_JUCE), b"ctl")
    assert vstpreset.from_carla(vstpreset.to_carla(p), VERB_ID) == p
    with pytest.raises(PresetError, match="VC2"):
        vstpreset.from_carla("AAAA", VERB_ID)


def test_presets_are_found_by_name_or_path(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".vst3" / "presets" / "Vital Audio" / "Vital"
    vstpreset.write(d / "Warm Pad.vstpreset", VstPreset(VERB_ID, b"x"))
    vstpreset.write(d / "Bass" / "Sub.vstpreset", VstPreset(VERB_ID, b"y"))
    assert vstpreset.available("Vital Audio", "Vital") == {"Bass/Sub": d / "Bass" / "Sub.vstpreset",
                                                           "Warm Pad": d / "Warm Pad.vstpreset"}
    assert vstpreset.find("warm pad", "Vital Audio", "Vital")[0] == d / "Warm Pad.vstpreset"
    assert vstpreset.find(str(d / "Warm Pad.vstpreset"), None, "x")[0] == d / "Warm Pad.vstpreset"
    assert "did you mean 'Warm Pad'" in vstpreset.find("Warm Pd", "Vital Audio", "Vital")[1]
    assert "save one with `r7sctl preset save`" in vstpreset.find("x", "Other", "Thing")[1]
    assert "must be absolute" in vstpreset.find("rel/x.vstpreset", None, "x")[1]
    assert vstpreset.user_preset_path("A/B", "P", "n") == tmp_path / ".vst3/presets/A_B/P/n.vstpreset"
    with pytest.raises(PresetError):
        vstpreset.user_preset_path("A", "P", "../evil")


def test_validation_checks_the_preset_file(vst3_dir, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HOME", str(tmp_path))
    verb = dict(VERB, classId=VERB_ID)
    w = world()
    w.vst3_probe = lambda b: verb
    d = tmp_path / ".vst3" / "presets" / "Damien Zammit" / "ZamVerb"
    vstpreset.write(d / "big.vstpreset", VstPreset(VERB_ID, b"x"))
    vstpreset.write(d / "other.vstpreset", VstPreset("1" * 32, b"x"))
    (d / "junk.vstpreset").write_bytes(b"nope")

    def errors(ref):
        r = parse(CARLA + rig(plugins=f"- {{id: v, vst3: ZamVerb, host: carla, preset: '{ref}'}}"))
        from r7s.validate import validate_environment  # noqa: PLC0415
        return [x.message for x in validate_environment(r, w) if x.severity == "error"]

    assert errors("big") == []
    assert "is for another plugin" in errors("other")[0]
    assert "not a .vstpreset file" in errors("junk")[0]
    assert "no preset 'bog'" in errors("bog")[0]


def test_a_vst3_preset_reaches_the_helper_and_only_rig_values_are_sent(tmp_path, monkeypatch):
    from .test_reconciler import CARLA as CARLA_HOST  # noqa: PLC0415
    from .test_reconciler import DEVICE, Rig, rig_doc

    monkeypatch.setenv("HOME", str(tmp_path))
    bundle = tmp_path / "vst3" / "ZamVerb.vst3"
    bundle.mkdir(parents=True)
    monkeypatch.setenv("VST3_PATH", str(bundle.parent))
    preset = tmp_path / ".vst3" / "presets" / "Damien Zammit" / "ZamVerb" / "big.vstpreset"
    vstpreset.write(preset, VstPreset(VERB_ID, b"x"))
    h = Rig(tmp_path / "h")
    h.world.vst3_probe = lambda b: dict(VERB, classId=VERB_ID)
    h.put(DEVICE + "---" + CARLA_HOST + "---" + rig_doc(
        plugins="[{id: verb, vst3: ZamVerb, host: carla, preset: big, parameters: {wet_dry: 0.1}}]"))
    h.sync()
    verb = h.backends["carla"].latest("verb")
    assert verb.spec.preset_path == str(preset)
    assert verb.params == {"wet_dry": 0.1}
    assert h.r.desired.plugins["verb"].params == {"wet_dry": 0.1}  # master_level stays the preset's


def test_saving_a_preset_through_the_api(tmp_path, monkeypatch):
    from r7s.api import Api  # noqa: PLC0415

    from .test_reconciler import AMP, DEVICE, Rig, rig_doc  # noqa: PLC0415
    from .test_reconciler import CARLA as CARLA_HOST

    monkeypatch.setenv("HOME", str(tmp_path))
    bundle = tmp_path / "vst3" / "ZamVerb.vst3"
    bundle.mkdir(parents=True)
    monkeypatch.setenv("VST3_PATH", str(bundle.parent))
    h = Rig(tmp_path / "h")
    h.world.vst3_probe = lambda b: dict(VERB, classId=VERB_ID)
    api = Api(h.store, h.r, make_world=lambda res: h.world, hw_snapshot=h.snapshot)
    h.put(DEVICE + "---" + CARLA_HOST + "---" + rig_doc(
        plugins=f"[{{id: verb, vst3: ZamVerb, host: carla}}, {{id: amp, lv2: '{AMP}', host: carla}}]"))
    h.sync()

    def save(plugin, body):
        out = {}
        t = threading.Thread(target=lambda: out.update(r=api.save_preset(plugin, body)))
        t.start()
        while not h.r._window_requests and t.is_alive():
            pass
        h.sync(1)
        t.join(5)
        return out["r"]

    code, resp = save("verb", {"name": "big"})
    target = tmp_path / ".vst3" / "presets" / "Damien Zammit" / "ZamVerb" / "big.vstpreset"
    assert code == 200 and resp["path"] == str(target) and resp["preset"] == "big"
    assert vstpreset.read(target) == VstPreset(VERB_ID, b"state of verb")
    assert save("verb", {"name": "big"})[0] == 409  # exists
    assert save("verb", {"name": "big", "overwrite": True})[0] == 200
    code, resp = save("amp", {"name": "x"})
    assert code == 409 and "VST3 and VST2 plugins on Carla hosts" in resp["error"]
    assert any(e.reason == "PresetSaved" for e in h.r.events)
