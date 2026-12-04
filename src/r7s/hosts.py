"""Plugin hosts: which PluginHost runs each plugin, and what its driver can do.

A PluginHost names a driver plus its settings (docs/DESIGN.md, PluginHost).
Rigs refer to hosts by name; the built-in `jalv` host always exists unless a
stored PluginHost/jalv replaces it.
"""

from __future__ import annotations

from dataclasses import dataclass

from .loader import LoadResult
from .lv2.model import Plugin, Port
from .schema import BUILTIN_HOST, JalvHostSpec, PluginHostSpec, PluginSpec, RigSpec


@dataclass(frozen=True)
class Capabilities:
    formats: frozenset[str]
    ui: bool  # can show native plugin windows and stay controllable
    presets: bool
    implemented: bool = True


DRIVERS: dict[str, Capabilities] = {
    "jalv": Capabilities(frozenset({"lv2"}), ui=False, presets=True),
    # VST2 isn't wired up yet; CLAP needs a newer Carla than Ubuntu's 2.5.10.
    "carla": Capabilities(frozenset({"lv2", "vst3"}), ui=True, presets=True),
    "mod-host": Capabilities(frozenset({"lv2"}), ui=False, presets=False, implemented=False),
}


def jack_port_name(driver: str, plugin: Plugin, port: Port) -> str:
    """The JACK port a driver registers for a plugin's port.

    jalv uses the symbol. Carla uses the port's name for audio and CV, and
    its own `events-in`/`events-out` when the plugin has exactly one MIDI
    port in that direction (several MIDI ports keep their names).
    """
    if driver != "carla":
        return port.symbol
    if port.type == "midi":
        same = [q for q in plugin.ports if q.type == "midi" and q.direction == port.direction]
        if len(same) == 1:
            return "events-in" if port.direction == "input" else "events-out"
    return port.name


def config_spec(resources: LoadResult):
    cs = resources.of_kind("Config")
    return cs[0].resource.spec if cs else None


def builtin_host(resources: LoadResult) -> PluginHostSpec:
    """The built-in jalv host. Config's deprecated jalvPath still sets its path."""
    cfg = config_spec(resources)
    path = cfg.jalv_path if cfg else None
    return PluginHostSpec(driver="jalv", jalv=JalvHostSpec(path=path) if path else None)


def host_specs(resources: LoadResult) -> dict[str, PluginHostSpec]:
    """Every PluginHost by name, the built-in one included."""
    out = {BUILTIN_HOST: builtin_host(resources)}
    for r in resources.of_kind("PluginHost"):
        out[r.name] = r.resource.spec
    return out


def default_host(resources: LoadResult) -> str:
    cfg = config_spec(resources)
    return (cfg.default_host if cfg else None) or BUILTIN_HOST


def host_for(plugin: PluginSpec, rig: RigSpec, default: str) -> str:
    """First match wins: plugin, rig, Config defaultHost, built-in."""
    return plugin.host or rig.host or default
