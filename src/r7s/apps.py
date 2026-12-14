"""Apps: standalone programs run as part of a rig (docs/DESIGN.md, App).

An App is described to the rest of r7s with the same `Plugin` model LV2 and
VST3 plugins use (format "app"), so validation, connections and status work
without App cases: its audio outputs are ports, and `midi_in` stands for
the MIDI r7s routes into the program over the ALSA sequencer.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .backend.base import client_name
from .loader import LoadResult
from .lv2.model import Plugin, Port
from .schema import AppSpec, MidiPreset

MIDI_IN = "midi_in"


def app_specs(resources: LoadResult) -> dict[str, AppSpec]:
    return {r.name: r.resource.spec for r in resources.of_kind("App")}


def app_plugin(name: str, spec: AppSpec) -> Plugin:
    ports = [Port(index=i, symbol=o, name=o, direction="output", type="audio")
             for i, o in enumerate(spec.audio.outputs)]
    if spec.midi is not None:
        # Not a JACK port: r7s connects MIDI into the program with ALSA
        # sequencer subscriptions (see AppMidi).
        ports.append(Port(index=len(ports), symbol=MIDI_IN, name=MIDI_IN, direction="input", type="midi"))
    return Plugin(uri=f"app:{name}", name=name, bundle="", format="app", ui_types=["app"], ports=ports)


def preset_messages(p: MidiPreset) -> tuple[bytes, ...]:
    """The MIDI a preset sends, in order: bank, program, CCs, raw."""
    ch = p.channel - 1
    out = []
    if p.bank is not None:
        out += [bytes([0xB0 | ch, 0, p.bank >> 7]), bytes([0xB0 | ch, 32, p.bank & 0x7F])]
    if p.program is not None:
        out.append(bytes([0xC0 | ch, p.program]))
    out += [bytes([0xB0 | ch, num, val]) for num, val in p.cc.items()]
    out += [bytes.fromhex(m) for m in p.midi]
    return tuple(out)


def describe_preset(p: MidiPreset) -> str:
    """Short, for events: "program 8, cc 74=40"."""
    parts = []
    if p.bank is not None:
        parts.append(f"bank {p.bank}")
    if p.program is not None:
        parts.append(f"program {p.program}")
    parts += [f"cc {n}={v}" for n, v in p.cc.items()]
    if p.midi:
        parts.append(f"{len(p.midi)} raw message(s)")
    if getattr(p, "args", None):  # Apps only
        parts.append("args " + " ".join(p.args))
    return ", ".join(parts)


def midi_port_name(plugin_id: str) -> str:
    """The sequencer port r7sd makes for an app; the program is started with
    its name (`{midi}`) and subscribes to it. "r7s-a midi" isn't a substring
    of "r7s-ab midi", so programs that match names by substring don't mix
    them up."""
    return f"{client_name(plugin_id)} midi"


def expand(command: list[str] | tuple[str, ...], plugin_id: str, state: Path | None) -> list[str]:
    values = {"midi": midi_port_name(plugin_id), "client": client_name(plugin_id), "id": plugin_id,
              "state": str(state) if state is not None else ""}
    out = []
    for arg in command:
        for k, v in values.items():
            arg = arg.replace("{" + k + "}", v)
        out.append(os.path.expanduser(arg))
    return out


def executable_problem(command: list[str]) -> str | None:
    """Why the program can't be started, or None."""
    prog = os.path.expanduser(command[0])
    if "/" in prog:
        if not os.path.isfile(prog):
            return f"{command[0]} not found"
        if not os.access(prog, os.X_OK):
            return f"{command[0]} isn't executable"
        return None
    return None if shutil.which(prog) else f"{prog} not found on PATH"
