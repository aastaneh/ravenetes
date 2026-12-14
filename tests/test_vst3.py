import json

import pytest

from r7s import vst3
from r7s.hosts import jack_port_name
from r7s.lv2.world import PluginWorld
from r7s.validate import validate_environment

from .conftest import LV2_DIR, parse, rig

VERB = {"name": "ZamVerb", "maker": "Damien Zammit", "category": 2, "hasWindow": True,
        "audioIns": 2, "audioOuts": 2, "midiIns": 0, "midiOuts": 0,
        "params": [{"index": 3, "symbol": "master_level", "name": "Master level", "unit": "dB",
                    "min": 0.0, "max": 1.0, "default": 0.5},
                   {"index": 4, "symbol": "wet_dry", "name": "Wet / Dry", "unit": "%",
                    "min": 0.0, "max": 1.0, "default": 0.5}]}
SYNTH = {"name": "Vital", "maker": "Vital Audio", "category": 1, "hasWindow": False,
         "audioIns": 0, "audioOuts": 2, "midiIns": 1, "midiOuts": 0, "params": []}
CARLA = "apiVersion: r7s/v1\nkind: PluginHost\nmetadata: {name: carla}\nspec: {driver: carla}\n---\n"


@pytest.fixture
def vst3_dir(tmp_path, monkeypatch):
    d = tmp_path / "vst3"
    for name in ("ZamVerb", "Vital"):
        (d / f"{name}.vst3" / "Contents" / "x86_64-linux").mkdir(parents=True)
        (d / f"{name}.vst3" / "Contents" / "x86_64-linux" / f"{name}.so").write_text("x")
    monkeypatch.setenv("VST3_PATH", str(d))
    return d


def fake_probe(calls):
    def probe(bundle):
        calls.append(bundle.name)
        return {"ZamVerb.vst3": VERB, "Vital.vst3": SYNTH}[bundle.name]
    return probe


def world(calls=None):
    w = PluginWorld.load([LV2_DIR], cache_dir=False)
    w.vst3_probe = fake_probe(calls if calls is not None else [])
    return w


def test_finding_bundles_by_name_and_path(vst3_dir, monkeypatch):
    assert vst3.find("ZamVerb")[0] == vst3_dir / "ZamVerb.vst3"
    assert vst3.find("ZamVerb.vst3")[0] == vst3_dir / "ZamVerb.vst3"
    assert vst3.find(str(vst3_dir / "Vital.vst3"))[0] == vst3_dir / "Vital.vst3"
    monkeypatch.setenv("HOME", str(vst3_dir.parent))
    assert vst3.find("~/vst3/Vital.vst3")[0] == vst3_dir / "Vital.vst3"
    assert "did you mean 'ZamVerb'" in vst3.find("ZamVreb")[1]
    assert "must be absolute" in vst3.find("plugins/X.vst3")[1]
    assert [b.name for b in vst3.installed()] == ["Vital.vst3", "ZamVerb.vst3"]


def test_probes_are_cached_until_the_bundle_changes(vst3_dir, tmp_path):
    calls = []
    cache = tmp_path / "cache"
    bundle = vst3_dir / "ZamVerb.vst3"
    a = vst3.load(bundle, cache, probe=fake_probe(calls))
    b = vst3.load(bundle, cache, probe=fake_probe(calls))
    assert calls == ["ZamVerb.vst3"] and a == b
    (bundle / "Contents" / "x86_64-linux" / "ZamVerb.so").write_text("upgraded")
    vst3.load(bundle, cache, probe=fake_probe(calls))
    assert calls == ["ZamVerb.vst3"] * 2
    entry = json.loads(next(cache.iterdir()).read_text())
    assert entry["path"] == str(bundle) and entry["version"] == vst3.PROBE_VERSION


def test_a_probed_plugin_looks_like_any_other(vst3_dir):
    verb = vst3.to_plugin(vst3_dir / "ZamVerb.vst3", VERB)
    assert verb.format == "vst3" and verb.has_ui and verb.classes == ["Delay"]
    assert [p.symbol for p in verb.ports] == ["input_1", "input_2", "output_1", "output_2", "master_level", "wet_dry"]
    assert verb.port("wet_dry").is_control_input and verb.port("master_level").name == "Master level (dB)"
    assert verb.port("master_level").unit is None  # values are 0..1, not dB
    assert jack_port_name("carla", verb, verb.port("output_1")) == "output_1"
    synth = vst3.to_plugin(vst3_dir / "Vital.vst3", SYNTH)
    assert jack_port_name("carla", synth, synth.port("midi_in")) == "events-in"


def test_the_helper_names_parameters_the_same_way():
    from r7s.backend import carla_host  # noqa: PLC0415 (redirects fd 1 on import, harmless in tests)

    assert carla_host.param_symbols(["Wet / Dry", "Master level", "Room", "Room", "2nd Osc"]) == [
        "wet_dry", "master_level", "room", "room_2", "p_2nd_osc"]


def test_validation_of_vst3_parameters_and_ports(vst3_dir):
    calls = []
    text = CARLA + rig(
        plugins="""
        - {id: syn, vst3: Vital, host: carla, ui: true}
        - id: verb
          vst3: ZamVerb
          host: carla
          parameters: {wet_dry: 0.3, master: 0.5, master_level: 2}
        """,
        audio="""
        - {from: "syn:output_1", to: "verb:input_1"}
        - {from: "syn:out_l", to: "verb:input_2"}
        """)
    msgs = [d.message for d in validate_environment(parse(text), world(calls)) if d.severity != "info"]
    assert "ZamVerb has no parameter 'master'; did you mean 'master_level'?" in msgs
    assert any("2 is outside master_level [0 .. 1]" in m for m in msgs)
    assert any("Vital has no port 'out_l'; audio outputs: output_1, output_2" in m for m in msgs)
    assert "Vital has no native window; ui: true does nothing" in msgs
    assert len(msgs) == 4 and sorted(calls) == ["Vital.vst3", "ZamVerb.vst3"]
    missing = CARLA + rig(plugins="- {id: v, vst3: Nope, host: carla}")
    assert any("VST3 plugin 'Nope' not found" in d.message for d in validate_environment(parse(missing), world()))


def _pe(path, machine=0x8664):
    """A minimal Windows DLL header: MZ, e_lfanew -> PE\\0\\0 + machine."""
    path.parent.mkdir(parents=True, exist_ok=True)
    head = bytearray(64)
    head[:2] = b"MZ"
    head[0x3C:0x40] = (64).to_bytes(4, "little")
    path.write_bytes(bytes(head) + b"PE\0\0" + machine.to_bytes(2, "little") + bytes(32))
    return path


def test_windows_plugins_are_recognised_from_their_binary(tmp_path, vst3_dir):
    assert vst3.platform_of(vst3_dir / "ZamVerb.vst3") == "native"
    assert vst3.platform_of(_pe(tmp_path / "Single.vst3")) == "win64"  # the old one-file layout
    bundle = tmp_path / "Bundle.vst3"
    _pe(bundle / "Contents" / "x86_64-win" / "Bundle.vst3")
    assert vst3.platform_of(bundle) == "win64"
    assert vst3.platform_of(_pe(tmp_path / "Old.vst3", 0x014C)) == "win32"
    (tmp_path / "Text.vst3").write_text("not a DLL")
    assert vst3.platform_of(tmp_path / "Text.vst3") == "native"


def test_the_wine_prefix_is_searched_after_the_linux_folders(tmp_path, monkeypatch):
    monkeypatch.delenv("VST3_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WINEPREFIX", str(tmp_path / "pfx"))
    wine = tmp_path / "pfx" / "drive_c" / "Program Files" / "Common Files" / "VST3"
    sm = _pe(wine / "ValhallaSupermassive.vst3")
    assert vst3.default_paths()[-1] == str(wine)
    assert vst3.find("ValhallaSupermassive")[0] == sm
    (tmp_path / ".vst3" / "ValhallaSupermassive.vst3").mkdir(parents=True)  # a Linux build wins by name
    assert vst3.find("ValhallaSupermassive")[0] == tmp_path / ".vst3" / "ValhallaSupermassive.vst3"


def test_a_windows_plugin_probes_through_wine_and_keeps_its_platform(tmp_path, monkeypatch):
    sm = _pe(tmp_path / "SM.vst3")
    seen = []
    plugin = vst3.load(sm, tmp_path / "cache", probe=lambda b: (seen.append(b), {**VERB, "platform": "win64"})[1])
    assert plugin.platform == "win64" and seen == [sm]
    assert vst3.load(sm, tmp_path / "cache", probe=lambda b: pytest.fail("cached")).platform == "win64"
    with pytest.raises(vst3.Vst3Error, match="win32 Windows plugin; r7s runs 64-bit Windows plugins only"):
        vst3.load(_pe(tmp_path / "Old.vst3", 0x014C), tmp_path / "cache", probe=lambda b: pytest.fail("probed"))
    monkeypatch.setattr(vst3.shutil, "which", lambda name: None)
    with pytest.raises(vst3.Vst3Error, match="Wine isn't installed"):
        vst3.run_probe(sm)


def test_the_platform_reaches_carla(tmp_path, monkeypatch):
    import os  # noqa: PLC0415
    import sys  # noqa: PLC0415

    from r7s.backend import carla  # noqa: PLC0415
    from r7s.backend.base import InstanceSpec  # noqa: PLC0415
    from r7s.desired import compute_desired  # noqa: PLC0415

    sm = _pe(tmp_path / "SM.vst3")
    w = world()
    w.vst3_probe = lambda b: {**VERB, "platform": "win64"}
    active = "---\napiVersion: r7s/v1\nkind: ActiveRig\nmetadata: {name: current}\nspec: {rig: r}\n"
    r = parse(CARLA + rig(plugins=f"- {{id: sm, vst3: '{sm}', host: carla}}") + active)
    spec = compute_desired(r, w, None).plugins["sm"].spec
    assert spec.platform == "win64" and spec.format == "vst3"
    sent = []
    real = carla.Helper.request
    monkeypatch.setattr(carla.Helper, "request", lambda self, msg, *a, **k: (sent.append(msg), real(self, msg, *a, **k))[1])
    fake = [sys.executable, str(__import__("pathlib").Path(__file__).with_name("carlafake.py"))]
    b = carla.CarlaBackend("carla", "shared", ["/lv2"], command=fake, env=dict(os.environ))
    inst = b.start(InstanceSpec("sm", str(sm), host="carla", format="vst3", platform="win64"), {})
    assert [m.get("platform") for m in sent if m.get("op") == "add"] == ["win64"]
    inst.stop()
    b.close()
