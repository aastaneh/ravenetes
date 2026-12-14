"""r7sctl window / r7sctl tray: plugin windows, live (the YAML is unchanged)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import click

from .cli_ops import _call, _err, _socket_option, _table
from .client import Client, default_socket

SYSTEM_PYTHON = "/usr/bin/python3"


def _window_rows(st: dict) -> tuple[str | None, list[list[str]]]:
    rig = st.get("activeRig")
    plugins = ((st.get("rigs") or {}).get(rig) or {}).get("plugins") or {} if rig else {}
    rows = [[pid, p.get("host") or "-", p.get("state") or "-", p.get("window") or "-", p.get("windowNote") or ""]
            for pid, p in plugins.items()]
    return rig, rows


def tray_pythonpath(package_dir: Path, base: Path) -> Path:
    """A directory holding only an `r7s` link to this package, for the system
    Python's path: it must not see r7s's virtualenv (other packages, built for
    another Python)."""
    shim = base / "r7s-tray-path"
    shim.mkdir(parents=True, exist_ok=True)
    link = shim / "r7s"
    if not (link.is_symlink() and Path(os.readlink(link)) == package_dir):
        tmp = shim / f".r7s.{os.getpid()}"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(package_dir)
        os.replace(tmp, link)
    return shim


def register(main: click.Group) -> None:
    @main.group()
    def window():
        """Open or close plugin windows (Carla hosts). Live only: the YAML is unchanged."""

    @window.command("list")
    @click.option("-o", "--output", type=click.Choice(["table", "json"]), default="table", show_default=True)
    @_socket_option
    def window_list(output, socket):
        """The active rig's plugins and their windows."""
        _, st = _call(Client(socket), "GET", "/v1/status")
        rig, rows = _window_rows(st)
        if output == "json":
            click.echo(json.dumps([dict(zip(["plugin", "host", "state", "window", "note"], r)) for r in rows],
                                  indent=2))
            return
        if not rig:
            click.echo("No active rig.")
            return
        click.echo(_table(rows, ["PLUGIN", "HOST", "STATE", "WINDOW", "NOTE"]))

    def _set(plugin: str, open_: bool, socket: str | None) -> None:
        code, resp = _call(Client(socket), "POST", f"/v1/plugins/{plugin}/window",
                           {"open": open_, "source": "r7sctl"})
        if code != 200:
            _err(resp.get("error", f"HTTP {code}"))
            sys.exit(1)
        state = resp.get("window")
        click.echo(f"{plugin}: window {state}" + ("" if resp.get("changed") else " (already)"))

    @window.command("open")
    @click.argument("plugin")
    @_socket_option
    def window_open(plugin, socket):
        """Open a plugin's window."""
        _set(plugin, True, socket)

    @window.command("close")
    @click.argument("plugin")
    @_socket_option
    def window_close(plugin, socket):
        """Close a plugin's window."""
        _set(plugin, False, socket)

    @main.group()
    def preset():
        """Save plugin state as presets (VST3 and VST2 on Carla hosts)."""

    @preset.command("save")
    @click.argument("plugin")
    @click.argument("name")
    @click.option("--force", is_flag=True, help="Replace a preset with the same name.")
    @click.option("--path", "path", metavar="FILE", help="Write here instead of the plugin's preset folder.")
    @_socket_option
    def preset_save(plugin, name, force, path, socket):
        """Save PLUGIN's current state (everything set in its window) as preset NAME.

        A VST3's goes in ~/.vst3/presets/<Vendor>/<Plugin>/NAME.vstpreset, where
        other VST3 hosts find it too; a VST2's in ~/.vst/presets/<Vendor>/<Plugin>/,
        as NAME.fxb (the plugin's state) or NAME.fxp (its parameter values).
        Then use it in the rig: preset: NAME
        """
        body = {"name": name, "overwrite": force}
        if path:
            body["path"] = os.path.abspath(os.path.expanduser(path))
        code, resp = _call(Client(socket), "POST", f"/v1/plugins/{plugin}/preset", body)
        if code != 200:
            _err(resp.get("error", f"HTTP {code}"))
            sys.exit(1)
        click.echo(f"Saved {plugin}'s state to {resp['path']}")
        click.echo(f"To load it when the rig starts, add to {plugin} in the rig:  preset: {json.dumps(resp['preset'])}")

    @main.command()
    @_socket_option
    def tray(socket):
        """Run the plugin-window tray icon (needs python3-pyqt5).

        It runs in the foreground; start it with your session, e.g. in i3:
        exec --no-startup-id r7sctl tray
        """
        if not os.access(SYSTEM_PYTHON, os.X_OK):
            _err(f"the tray runs under {SYSTEM_PYTHON}, which isn't there")
            sys.exit(1)
        probe = subprocess.run([SYSTEM_PYTHON, "-c", "import PyQt5.QtWidgets"], capture_output=True, text=True,
                               check=False)
        if probe.returncode != 0:
            _err("the tray needs the system's PyQt5: sudo apt install python3-pyqt5")
            sys.exit(1)
        base = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
        shim = tray_pythonpath(Path(__file__).resolve().parent, base)
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "VIRTUAL_ENV")}
        env["PYTHONPATH"] = str(shim)
        os.execve(SYSTEM_PYTHON, [SYSTEM_PYTHON, "-m", "r7s.tray", "--socket", socket or default_socket()], env)
