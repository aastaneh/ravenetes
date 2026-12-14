import base64
import struct
import threading

import pytest

from r7s import fxp
from r7s.fxp import FxPreset, Program

from .conftest import parse, rig
from .test_vst3 import CARLA, LAMA, _pe, world

LAMA_ID = 0x416E446C  # 'AnDl'


def test_each_kind_round_trips():
    for p in (FxPreset("FxCk", LAMA_ID, 3, "Dorje", (0.25, 0.5)),
              FxPreset("FPCh", LAMA_ID, name="Warm", chunk=b"\x00state"),
              FxPreset("FBCh", LAMA_ID, chunk=b"bank", num_programs=4, current=2),
              FxPreset("FxBk", LAMA_ID, programs=(Program("A", (0.5,)), Program("B", (1.0,))), num_programs=2,
                       current=1)):
        q = fxp.parse(fxp.build(p))
        assert q == p, p.kind
    assert fxp.build(FxPreset("FxCk", LAMA_ID, name="x", params=(1.0,)))[16:20] == b"AnDl"
    assert fxp.id_text(LAMA_ID) == "AnDl" and fxp.id_text(1) == "0x00000001"
    # Banks are version 1 (JUCE refuses newer) unless they must record a current program.
    version = lambda p: struct.unpack(">i", fxp.build(p)[12:16])[0]  # noqa: E731
    assert version(FxPreset("FBCh", 1, chunk=b"x")) == 1 and version(FxPreset("FBCh", 1, chunk=b"x", current=3)) == 2


def test_a_file_written_elsewhere():
    """An FxCk laid out by hand as the VST2 SDK writes it (byteSize 0, as JUCE leaves it)."""
    data = (b"CcnK" + struct.pack(">i", 0) + b"FxCk" + struct.pack(">i", 1) + b"AnDl" + struct.pack(">ii", 1, 2)
            + b"Rabten".ljust(28, b"\0") + struct.pack(">2f", 0.5, 0.8))
    p = fxp.parse(data)
    assert (p.kind, p.name, p.fx_id) == ("FxCk", "Rabten", LAMA_ID) and p.params == pytest.approx((0.5, 0.8))
    assert p.suffix == ".fxp" and fxp.parse(fxp.build(FxPreset("FBCh", 1))).suffix == ".fxb"


@pytest.mark.parametrize(("data", "why"), [
    (bytes(1292), "no CcnK header"),  # a zero-filled file, as damaged ones are
    (b"CcnK" + bytes(4) + b"Nope" + bytes(20), "unknown preset kind 'Nope'"),
    (fxp.build(FxPreset("FxCk", 1, params=(0.1, 0.2)))[:-4], "values are cut short"),
    (fxp.build(FxPreset("FPCh", 1, chunk=b"abcdef"))[:-2], "chunk is cut short"),
])
def test_damaged_files_say_what_is_wrong(data, why):
    with pytest.raises(fxp.PresetError, match=why):
        fxp.parse(data)


def test_what_carla_gets():
    bank = FxPreset("FxBk", LAMA_ID, programs=(Program("A", (0.25,)), Program("B", (0.75,))), num_programs=2, current=1)
    fpch = FxPreset("FPCh", LAMA_ID, name="Warm", chunk=b"raw")
    # Native: the raw chunk, or values (a bank's current program).
    assert fxp.to_carla(fpch, "native") == {"chunk": base64.b64encode(b"raw").decode()}
    assert fxp.to_carla(bank, "native") == {"params": [0.75]}
    assert fxp.to_carla(FxPreset("FxCk", LAMA_ID, params=(0.5,)), "win32") == {"params": [0.5]}
    # Through the Wine bridge: bank files only, so a program chunk becomes a one-program bank.
    sent = fxp.parse(base64.b64decode(fxp.to_carla(fpch, "win64")["chunk"]))
    assert (sent.kind, sent.chunk, sent.fx_id) == ("FBCh", b"raw", LAMA_ID)
    how = fxp.to_carla(bank, "win32")
    sent = base64.b64decode(how["chunk"])
    assert sent[12:16] == struct.pack(">i", 1) and how["program"] == 1  # version 1; the program is selected after
    assert fxp.parse(sent).programs == bank.programs


def test_a_program_chunk_goes_into_the_plugins_bank():
    """TAL-U-No-62's bank is its programs' chunks end to end."""
    prog = FxPreset("FPCh", 0x32336435, name="80sBrassSaw", chunk=b"B" * 4)
    bank = b"aaaabbbbcccc"
    native = fxp.splice_program(prog, bank, "native", 3, 1)
    assert base64.b64decode(native["chunk"]) == b"aaaaBBBBcccc"
    bridged_bank = fxp.build(FxPreset("FBCh", 0x32336435, chunk=bank, num_programs=3))
    sent = fxp.parse(base64.b64decode(fxp.splice_program(prog, bridged_bank, "win32", 3, 2)["chunk"]))
    assert (sent.kind, sent.chunk, sent.num_programs) == ("FBCh", b"aaaabbbbBBBB", 3)
    assert fxp.splice_program(prog, b"a whole other layout", "native", 3, 1) is None  # sizes don't fit
    assert fxp.splice_program(prog, bank, "native", 1, 0) is None
    assert fxp.splice_program(FxPreset("FBCh", 1, chunk=b"x"), bank, "native", 3, 1) is None


def test_what_r7s_saves():
    raw = base64.b64encode(b"vital json").decode()
    data, suffix = fxp.from_carla({"chunk": raw}, 0x56697461, "native")
    assert suffix == ".fxb" and fxp.parse(data) == FxPreset("FBCh", 0x56697461, chunk=b"vital json", current=0)
    data, suffix = fxp.from_carla({"chunk": None, "params": [0.25, 0.5], "program": "Default"}, 1, "native")
    assert suffix == ".fxp" and fxp.parse(data) == FxPreset("FxCk", 1, name="Default", params=(0.25, 0.5))
    bridged = fxp.build(FxPreset("FxBk", LAMA_ID, programs=(Program("A", (0.1,)),), num_programs=1))
    assert fxp.from_carla({"chunk": base64.b64encode(bridged).decode()}, None, "win32") == (bridged, ".fxb")
    # The bridge's bank doesn't say which program was current; r7s records it.
    two = fxp.build(FxPreset("FxBk", LAMA_ID, programs=(Program("A", (0.1,)), Program("B", (0.2,))), num_programs=2))
    data, _ = fxp.from_carla({"chunk": base64.b64encode(two).decode(), "programIndex": 1}, None, "win32")
    assert fxp.parse(data).current == 1
    with pytest.raises(fxp.PresetError, match="unique ID"):
        fxp.from_carla({"chunk": raw}, None, "native")


def test_finding_presets_and_programs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / ".vst" / "presets" / "AudioNerdz" / "Delay Lama"
    fxp.write_bytes(d / "Chant.fxp", fxp.build(FxPreset("FxCk", LAMA_ID, params=(0.5,))))
    fxp.write_bytes(d / "Monks.fxb", fxp.build(FxPreset("FBCh", LAMA_ID, chunk=b"x")))
    progs = ["Rabten", "Dorje"]
    assert fxp.available("AudioNerdz", "Delay Lama") == {"Chant": d / "Chant.fxp", "Monks": d / "Monks.fxb"}
    assert fxp.find("Chant", "AudioNerdz", "Delay Lama", progs) == (d / "Chant.fxp", None, None)
    assert fxp.find("monks", "AudioNerdz", "Delay Lama", progs) == (d / "Monks.fxb", None, None)
    assert fxp.find("dorje", "AudioNerdz", "Delay Lama", progs) == (None, "Dorje", None)
    assert fxp.find(str(d / "Chant.fxp"), None, "x")[0] == d / "Chant.fxp"
    assert "did you mean 'Dorje'" in fxp.find("Dorej", "AudioNerdz", "Delay Lama", progs)[2]
    assert "save one with" in fxp.find("x", "Nobody", "Nothing")[2]
    assert fxp.user_preset_path("AudioNerdz", "Delay Lama", "Om", ".fxb") == d / "Om.fxb"


@pytest.fixture
def lama(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VST_PATH", str(tmp_path / "vst2"))
    _pe(tmp_path / "vst2" / "Delay Lama.dll", 0x014C)
    return tmp_path / ".vst" / "presets" / "AudioNerdz" / "Delay Lama"


def test_presets_in_a_rig(lama):
    from r7s.desired import compute_desired  # noqa: PLC0415
    from r7s.validate import validate_environment  # noqa: PLC0415

    fxp.write_bytes(lama / "Chant.fxp", fxp.build(FxPreset("FxCk", LAMA_ID, params=(0.5,))))
    fxp.write_bytes(lama / "Other.fxp", fxp.build(FxPreset("FxCk", 0x4D567262, params=(0.5,))))
    w = world()
    w.vst3_probe = lambda b: LAMA
    active = "---\napiVersion: r7s/v1\nkind: ActiveRig\nmetadata: {name: current}\nspec: {rig: r}\n"

    def check(preset):
        r = parse(CARLA + rig(plugins=f"- {{id: lama, vst2: Delay Lama, host: carla, preset: {preset}, "
                                      "parameters: {vowel: 0.2}}") + active)
        return r, [d.message for d in validate_environment(r, w) if d.severity == "error"]

    r, errs = check("Chant")
    assert errs == []
    d = compute_desired(r, w, None).plugins["lama"]
    assert d.spec.preset_path == str(lama / "Chant.fxp") and d.spec.preset_label is None
    assert d.params == {"vowel": 0.2} and d.preset_label == "Chant"  # the rest is the preset's
    r, errs = check("Dorje")
    assert errs == []
    d = compute_desired(r, w, None).plugins["lama"]
    assert d.spec.preset_label == "Dorje" and d.spec.preset_path is None and d.params == {"vowel": 0.2}
    assert "is for another plugin (ID MVrb, Delay Lama is AnDl)" in check("Other")[1][0]
    assert "no preset 'Nope'" in check("Nope")[1][0]


def test_saving_a_vst2_preset_through_the_api(lama, tmp_path, monkeypatch):
    from r7s.api import Api  # noqa: PLC0415

    from .test_reconciler import CARLA as CARLA_HOST
    from .test_reconciler import DEVICE, Rig, rig_doc  # noqa: PLC0415

    mverb = tmp_path / "vst2" / "MVerb.so"
    mverb.write_bytes(b"\x7fELF\x02" + bytes(59))
    h = Rig(tmp_path / "h")
    h.world.vst3_probe = lambda b: LAMA if b.name == "Delay Lama.dll" else dict(
        LAMA, name="MVerb", maker="DISTRHO", platform="native", uniqueId=0x4D567262, programs=[])
    api = Api(h.store, h.r, make_world=lambda res: h.world, hw_snapshot=h.snapshot)
    h.put(DEVICE + "---" + CARLA_HOST + "---" + rig_doc(
        plugins="[{id: lama, vst2: Delay Lama, host: carla}, {id: verb, vst2: MVerb, host: carla}]"))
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

    code, resp = save("lama", {"name": "Om"})  # bridged: Carla's chunk is the file
    assert code == 200 and resp["path"] == str(lama / "Om.fxb"), resp
    assert fxp.read(lama / "Om.fxb") == FxPreset("FBCh", LAMA_ID, chunk=b"state of lama", current=0)
    code, resp = save("verb", {"name": "Hall"})  # native, no chunk: its values
    target = tmp_path / ".vst" / "presets" / "DISTRHO" / "MVerb" / "Hall.fxp"
    assert code == 200 and resp["path"] == str(target)
    assert fxp.read(target) == FxPreset("FxCk", 0x4D567262, name="Dorje", params=(0.25, 0.75))
    assert save("verb", {"name": "Hall"})[0] == 409
    code, resp = save("verb", {"name": "x", "path": str(tmp_path / "out" / "mine")})
    assert code == 200 and resp["path"] == str(tmp_path / "out" / "mine.fxp")
