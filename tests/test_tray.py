import os

from r7s.cli_window import tray_pythonpath
from r7s.tray import IDLE_COLOR, PHASE_COLORS, acquire_lock, menu_model


def status(plugins, phase="Ready", rig="e2e", xruns=0, ui_url=None):
    return {"activeRig": rig, "ui": {"url": ui_url},
            "rigs": {rig: {"phase": phase, "xruns": xruns, "plugins": plugins}}}


def test_menu_lists_plugins_with_their_windows():
    m = menu_model(status({
        "verb": {"state": "Running", "host": "carla", "window": "open"},
        "syn": {"state": "Running", "host": "carla", "window": "closed"},
        "old": {"state": "Running", "host": "jalv", "window": "unsupported",
                "windowNote": "host jalv (jalv) can't show plugin windows"},
        "crashy": {"state": "CrashLoop", "host": "carla"},
    }, xruns=2, ui_url="http://localhost:7377/"))
    assert m.header == "Rig: e2e (Ready)" and m.color == PHASE_COLORS["Ready"]
    assert m.tooltip == "r7s: Rig/e2e Ready, 2 xruns" and m.web_url == "http://localhost:7377/"
    by = {e.plugin: e for e in m.entries}
    assert by["verb"].checked and by["verb"].enabled and by["verb"].label == "verb"
    assert not by["syn"].checked and by["syn"].enabled
    assert not by["old"].enabled and by["old"].label == "old  (headless: jalv)"
    assert not by["crashy"].enabled and by["crashy"].label == "crashy  (crashloop)"


def test_menu_when_idle_or_down():
    assert menu_model({"activeRig": None}).header == "No active rig"
    down = menu_model(None)
    assert down.down and down.color == IDLE_COLOR and down.header == "r7sd is not running"
    assert menu_model(status({}, phase="Degraded")).color == PHASE_COLORS["Degraded"]


def test_one_tray_per_socket(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    first = acquire_lock("/run/a.sock")
    assert first is not None
    assert acquire_lock("/run/a.sock") is None
    assert acquire_lock("/run/b.sock") is not None
    first.close()
    assert acquire_lock("/run/a.sock") is not None


def test_the_system_python_sees_only_r7s(tmp_path):
    pkg = tmp_path / "src" / "r7s"
    pkg.mkdir(parents=True)
    shim = tray_pythonpath(pkg, tmp_path)
    assert os.listdir(shim) == ["r7s"] and (shim / "r7s").resolve() == pkg
    other = tmp_path / "elsewhere" / "r7s"
    other.mkdir(parents=True)
    tray_pythonpath(other, tmp_path)  # a moved checkout: the link follows
    assert (shim / "r7s").resolve() == other and os.listdir(shim) == ["r7s"]
