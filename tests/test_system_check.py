import stat

from r7s.cli_system import check_jalv


def fake_jalv(dirpath, version, patched=False):
    bindir = dirpath / "bin"
    bindir.mkdir(parents=True)
    exe = bindir / "jalv"
    exe.write_text(f"#!/bin/sh\necho 'jalv {version} <http://drobilla.net/software/jalv>'\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    if patched:
        (dirpath / "share" / "r7s-jalv").mkdir(parents=True)
        (dirpath / "share" / "r7s-jalv" / "PATCHED").write_text("0001\n")
    return str(exe)


def test_check_jalv_versions(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    distro = fake_jalv(tmp_path / "distro", "1.8.0")
    c = check_jalv(distro)
    assert c.status == "fail" and "ignores live parameter changes" in c.detail and "build.sh" in c.hint
    assert check_jalv(fake_jalv(tmp_path / "patched", "1.8.0", patched=True)).status == "ok"
    assert check_jalv(fake_jalv(tmp_path / "new", "1.10.0")).status == "ok"
    monkeypatch.setattr("r7s.backend.jalv.PATCHED_PREFIX", tmp_path / "none")
    monkeypatch.delenv("R7S_JALV", raising=False)
    assert check_jalv(None).status == "fail"


# --- plugin formats -------------------------------------------------------

from pathlib import Path  # noqa: E402

from r7s import vst3  # noqa: E402
from r7s.cli_system import Check, FormatFacts, check_wine, format_checks  # noqa: E402


def _elf(path: Path, machine: int, bits: int = 2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF" + bytes([bits, 1]) + bytes(12) + machine.to_bytes(2, "little") + bytes(40))
    return path


def test_the_cpu_a_linux_plugin_is_built_for(tmp_path):
    assert vst3.elf_cpu(_elf(tmp_path / "a.so", 0x3E)) == "x86_64"
    assert vst3.elf_cpu(_elf(tmp_path / "b.so", 0xB7)) == "aarch64"
    assert vst3.elf_cpu(_elf(tmp_path / "c.so", 0x03, bits=1)) == "i386"
    (tmp_path / "d.dll").write_bytes(b"MZ" + bytes(100))
    assert vst3.elf_cpu(tmp_path / "d.dll") is None
    bundle = tmp_path / "Synth.vst3"
    _elf(bundle / "Contents" / "x86_64-linux" / "Synth.so", 0x3E)
    _elf(bundle / "Contents" / "aarch64-linux" / "Synth.so", 0xB7)
    (bundle / "Contents" / "Resources").mkdir()
    assert vst3.linux_cpus(bundle) == {"x86_64", "aarch64"}
    assert vst3.linux_cpus(_elf(tmp_path / "e.so", 0xB7)) == {"aarch64"}


def facts(**kw) -> FormatFacts:
    """A fully set up x86-64 laptop, changed by kw."""
    base = dict(cpu="x86_64", jalv=Check("jalv", "ok", "1.8.0 (patched)"), carla=True, lv2=398,
                lv2_where="in 2 of 4 paths (defaults)", vst3={"here": 19, "other": 0}, vst2={"here": 34, "other": 0},
                wine=True, bridges={"64": None, "32": None}, wine32_loader=True, windows={"win64": 2, "win32": 19})
    return FormatFacts(**{**base, **kw})


def by_name(checks):
    return {c.name: c for c in checks}


def test_a_set_up_laptop_runs_everything_but_clap():
    c = by_name(format_checks(facts()))
    assert list(c) == ["LV2", "VST3", "VST2", "Windows 64-bit", "Windows 32-bit", "CLAP"]
    assert all(c[n].status == "ok" for n in list(c)[:-1]) and c["CLAP"].status == "info"
    assert "jalv and Carla" in c["LV2"].detail and "19 in the Wine prefix" in c["Windows 32-bit"].detail


def test_a_raspberry_pi_runs_linux_plugins_and_says_why_not_windows_ones():
    c = by_name(format_checks(facts(cpu="aarch64", wine=False, vst3={"here": 2, "other": 3}, windows={})))
    assert c["LV2"].status == "ok"
    assert c["VST3"].status == "warn" and "3 more are built only for another CPU (not aarch64)" in c["VST3"].detail
    for n in ("Windows 64-bit", "Windows 32-bit"):
        assert c[n].status == "info" and "not on aarch64" in c[n].detail and c[n].hint is None


def test_whats_missing_is_named_and_its_a_warning_only_when_plugins_wont_load():
    c = by_name(format_checks(facts(wine=False)))
    assert c["Windows 64-bit"].status == "warn" and "Wine" in c["Windows 64-bit"].detail
    assert "2 installed won't load" in c["Windows 64-bit"].detail and "apt install wine" in c["Windows 64-bit"].hint
    c = by_name(format_checks(facts(bridges={"64": None, "32": ("x is missing", "sudo apt install y")},
                                    windows={"win64": 1})))
    assert c["Windows 64-bit"].status == "ok"
    assert c["Windows 32-bit"].status == "info" and c["Windows 32-bit"].hint == "sudo apt install y"
    c = by_name(format_checks(facts(wine32_loader=False)))
    assert c["Windows 32-bit"].status == "warn" and "32-bit loader" in c["Windows 32-bit"].detail
    c = by_name(format_checks(facts(carla=False, vst3={"here": 0, "other": 0})))
    assert c["LV2"].detail.endswith("runs on jalv") and c["VST3"].status == "info"
    assert c["VST2"].status == "warn" and "needs Carla" in c["VST2"].detail
    c = by_name(format_checks(facts(carla=False, jalv=Check("jalv", "fail", "not found", "build jalv"))))
    assert c["LV2"].status == "warn" and c["LV2"].hint == "build jalv"
    assert by_name(format_checks(facts(lv2=0)))["LV2"].status == "warn"


def test_wine_isnt_suggested_on_a_cpu_that_cant_run_the_bridges(monkeypatch):
    monkeypatch.setattr(vst3, "machine_cpu", lambda: "aarch64")
    assert check_wine(Path("/nowhere")) == []
