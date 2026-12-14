import json
import os
from pathlib import Path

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
    with pytest.raises(vst3.Vst3Error, match="for a CPU r7s can't run"):
        vst3.load(_pe(tmp_path / "Arm.vst3", 0xAA64), tmp_path / "cache", probe=lambda b: pytest.fail("probed"))
    monkeypatch.setattr(vst3.shutil, "which", lambda name: None)
    with pytest.raises(vst3.Vst3Error, match="Wine isn't installed"):
        vst3.run_probe(sm)


def _elf(path, bits=64):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF" + bytes([2 if bits == 64 else 1]) + bytes(59))
    return path


LAMA = {"name": "Delay Lama", "maker": "AudioNerdz", "category": 1, "hasWindow": True, "platform": "win32",
        "uniqueId": 0x416E446C, "programs": ["Rabten", "Dorje"],
        "audioIns": 0, "audioOuts": 2, "midiIns": 1, "midiOuts": 1,
        "params": [{"index": 1, "symbol": "vowel", "name": "Vowel", "unit": "Vowel",
                    "min": 0.0, "max": 1.0, "default": 0.5}]}


@pytest.fixture
def vst2_prefix(tmp_path, monkeypatch):
    """Linux VST2s in ~/.vst and /usr-like folders, Windows ones in a Wine
    prefix's VST2 folders (in vendor subfolders, as installers do)."""
    monkeypatch.delenv("VST_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WINEPREFIX", str(tmp_path / "pfx"))
    drive = tmp_path / "pfx" / "drive_c"
    _pe(drive / "Program Files (x86)" / "Common Files" / "VST2" / "Delay Lama.dll", 0x014C)
    _pe(drive / "Program Files" / "VSTPlugins" / "Valhalla" / "ValhallaSupermassive_x64.dll")
    _elf(tmp_path / ".vst" / "MVerb-vst.so")
    _elf(tmp_path / ".vst" / "carla.vst" / "carla-vst.so")  # Carla's own plugin: skipped
    _elf(tmp_path / ".vst" / "Old32.so", bits=32)
    return tmp_path


def test_vst2s_are_found_by_file_name_in_vendor_folders(vst2_prefix, monkeypatch):
    paths = [p for p in vst3.default_paths("vst2") if not p.startswith("/usr")]  # not this machine's
    assert paths[0] == "~/.vst" and len(paths) == 7
    monkeypatch.setenv("VST_PATH", ":".join(os.path.expanduser(p) for p in paths))
    names = {vst3.name_of(q, "vst2"): vst3.platform_of(q) for q in vst3.installed(fmt="vst2")}
    assert names == {"MVerb-vst": "native", "Old32": "linux32", "Delay Lama": "win32",
                     "ValhallaSupermassive_x64": "win64"}
    lama = vst3.find("Delay Lama", fmt="vst2")[0]
    assert lama.name == "Delay Lama.dll" and vst3.find("Delay Lama.dll", fmt="vst2")[0] == lama
    assert vst3.find("ValhallaSupermassive_x64", fmt="vst2")[0].parent.name == "Valhalla"
    assert "did you mean 'Delay Lama'" in vst3.find("Delay Llama", fmt="vst2")[1]
    assert vst3.find("Delay Lama")[0] is None  # not a VST3
    with pytest.raises(vst3.Vst3Error, match="32-bit Linux plugin"):
        vst3.load(vst2_prefix / ".vst" / "Old32.so", vst2_prefix / "cache", probe=lambda b: pytest.fail("probed"),
                  fmt="vst2")


def test_a_vst2_keeps_carlas_midi_port_names(vst2_prefix):
    lama = vst3.find("Delay Lama", fmt="vst2")[0]
    assert lama is not None
    plugin = vst3.load(lama, vst2_prefix / "cache", probe=lambda b: LAMA, fmt="vst2")
    assert plugin.format == "vst2" and plugin.platform == "win32" and plugin.ui_types == ["vst2"]
    midi = {p.symbol: jack_port_name("carla", plugin, p) for p in plugin.ports if p.type == "midi"}
    assert midi == {"midi_in": "event-in", "midi_out": "event-out"}  # through Carla's Wine bridge
    for fmt in ("vst2", "vst3"):  # native plugins: Carla's usual names
        synth = vst3.to_plugin(lama, SYNTH, fmt)
        assert [jack_port_name("carla", synth, p) for p in synth.ports if p.type == "midi"] == ["events-in"]


def test_a_vst2_in_a_rig(vst2_prefix):
    from r7s.desired import compute_desired  # noqa: PLC0415

    w = world()
    w.vst3_probe = lambda b: LAMA
    active = "---\napiVersion: r7s/v1\nkind: ActiveRig\nmetadata: {name: current}\nspec: {rig: r}\n"
    r = parse(CARLA + rig(plugins="- {id: lama, vst2: Delay Lama, host: carla, parameters: {vowel: 0.2}}") + active)
    assert [d.message for d in validate_environment(r, w) if d.severity == "error"] == []
    d = compute_desired(r, w, None).plugins["lama"]
    assert (d.spec.format, d.spec.platform, d.params["vowel"]) == ("vst2", "win32", 0.2)
    bad = parse(CARLA + rig(plugins="- {id: x, clap: y, preset: Monk}"))
    assert any("'preset' only applies to lv2, vst3 and vst2" in d.message for d in bad.report.diagnostics)


def test_the_32_bit_wine_launcher(tmp_path, monkeypatch):
    from r7s.backend import carla_host  # noqa: PLC0415

    monkeypatch.delenv("R7S_WINE", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(carla_host, "WINE32_LOADER", str(tmp_path / "no-wine32"))
    assert carla_host.wine_launcher() == "wine"  # no 32-bit loader: plain wine
    w32, w64 = tmp_path / "i386" / "wine", tmp_path / "x86_64" / "wine"
    for f in (w32, w64):
        f.parent.mkdir()
        f.write_text("#!/bin/sh\n")
        f.chmod(0o755)
    monkeypatch.setattr(carla_host, "WINE32_LOADER", str(w32))
    monkeypatch.setattr(carla_host, "WINE64_DIR", str(w64.parent))
    path = carla_host.wine_launcher()
    assert path == str(tmp_path / "run" / "r7s-wine" / "wine")
    text = Path(path).read_text()
    assert f'exec "{w32}" "$@"' in text and f'"{w64.parent}/wineserver" -p 30' in text
    wine64 = (tmp_path / "run" / "r7s-wine" / "wine64").read_text()  # Carla's 64-bit bridges
    assert f'exec "{w64}" "$@"' in wine64
    assert carla_host.wine_launcher() == path  # rewriting is harmless
    monkeypatch.setenv("R7S_WINE", "/opt/wine/bin/wine")
    assert carla_host.wine_launcher() == "/opt/wine/bin/wine"


def test_a_missing_windows_bridge_says_what_to_install(tmp_path, monkeypatch):
    from r7s.backend import carla_host  # noqa: PLC0415

    monkeypatch.setattr(carla_host, "LIB_DIR", str(tmp_path))
    assert carla_host.bridge_missing("native") is None
    assert "sudo apt install carla-bridge-win32 carla-bridge-wine32" in carla_host.bridge_missing("win32")
    (tmp_path / "carla-bridge-win64.exe").write_text("")
    (tmp_path / "jackbridge-wine64.dll").write_text("")
    assert carla_host.bridge_missing("win64") is None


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
