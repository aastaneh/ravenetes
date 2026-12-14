"""Admission checks.

Tier 1 (structural) needs nothing but the resources themselves.
Tier 2 (environmental) checks rigs against installed plugin metadata; device
presence checks will join it once r7s can see the live JACK graph.
"""

from __future__ import annotations

import difflib
import math
import re
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .diagnostics import Diagnostic
from .endpoints import EndpointError, parse_device_port, parse_endpoint
from .loader import Loaded, LoadResult
from .lv2.model import Plugin, Port
from .lv2.world import PluginWorld
from .hosts import DRIVERS, default_host, host_for, host_specs, jack_port_name
from .schema import APP_HOST, BUILTIN_HOST, Display, ParamMapping, PluginHostSpec, Rig, param_initial

SECTIONS = ("audio", "midi")
EPS = 1e-6
# jalv's console parses `preset URI` with sscanf("%1023[a-zA-Z0-9_:/-.#]").
PRESET_URI_RE = re.compile(r"^[A-Za-z0-9_:/\-.#]{1,1023}$")


@dataclass
class Known:
    """Names that exist outside the input set (e.g. in the daemon's store)."""

    devices: frozenset[str] = frozenset()
    rigs: frozenset[str] = frozenset()
    hosts: frozenset[str] = frozenset()
    apps: frozenset[str] = frozenset()


def _a(word: str) -> str:
    return f"an {word}" if word[:1] in "aeiou" else f"a {word}"


def _close(word: str, options: Iterable[str]) -> str:
    match = difflib.get_close_matches(word, list(options), n=1, cutoff=0.6)
    return f"; did you mean {match[0]!r}?" if match else ""


# --- tier 1 ----------------------------------------------------------------


def validate_structure(
    result: LoadResult, known: Known = Known(), strict_refs: bool = False
) -> list[Diagnostic]:
    """Structural checks. With strict_refs, unresolved references are errors
    (apply time); otherwise warnings, because the daemon may define them."""
    ref_sev = "error" if strict_refs else "warning"
    devices = {r.name for r in result.of_kind("Device")} | known.devices
    rigs = {r.name for r in result.of_kind("Rig")} | known.rigs
    hosts = HostNames(
        names={BUILTIN_HOST, *(r.name for r in result.of_kind("PluginHost")), *known.hosts},
        specs=host_specs(result),
        default=default_host(result),
    )
    apps = {r.name for r in result.of_kind("App")} | known.apps
    device_specs = {r.name: r.resource.spec for r in result.of_kind("Device")}
    out: list[Diagnostic] = []

    for r in result.of_kind("Rig"):
        out.extend(_check_rig(r, devices, hosts, ref_sev, apps))
        out.extend(_check_rig_devices(r, devices, device_specs, ref_sev))

    for h in result.of_kind("PluginHost"):
        spec: PluginHostSpec = h.resource.spec
        caps = DRIVERS[spec.driver]
        if spec.driver == "app" or h.name == APP_HOST:
            out.append(h.diag("error", "apps run on r7s's built-in app runner: describe the program with "
                              "kind: App, not a PluginHost", ("spec", "driver") if spec.driver == "app" else ()))
            continue
        if not caps.implemented:
            out.append(h.diag("error", f"the {spec.driver} driver isn't implemented yet; use driver: jalv",
                              ("spec", "driver")))
        elif spec.display == Display.always and not caps.ui:
            out.append(h.diag("error", f"the {spec.driver} driver can't show plugin windows, so display: always "
                              "can never be met; use auto or never", ("spec", "display")))

    actives = result.of_kind("ActiveRig")
    for extra in actives[1:]:
        out.append(extra.diag("error", f"only one ActiveRig allowed; also defined as {actives[0].ref}"))
    for a in actives:
        if a.resource.spec.rig not in rigs:
            out.append(
                a.diag(ref_sev, f"no Rig named {a.resource.spec.rig!r}" + _close(a.resource.spec.rig, rigs), ("spec", "rig"))
            )

    configs = result.of_kind("Config")
    for extra in configs[1:]:
        out.append(extra.diag("error", f"only one Config allowed; also defined as {configs[0].ref}"))
    for c in configs:
        spec = c.resource.spec
        if spec.default_host and spec.default_host not in hosts.names:
            out.append(c.diag(ref_sev, f"no PluginHost named {spec.default_host!r}"
                              + _close(spec.default_host, hosts.names), ("spec", "defaultHost")))
        if spec.jalv_path is not None:
            if any(h.name == BUILTIN_HOST for h in result.of_kind("PluginHost")) or BUILTIN_HOST in known.hosts:
                msg = (f"jalvPath is ignored: PluginHost/{BUILTIN_HOST} replaces the built-in host; "
                       "set its spec.jalv.path instead")
            else:
                msg = (f"jalvPath is deprecated; apply a PluginHost named {BUILTIN_HOST!r} with "
                       "spec.jalv.path instead")
            out.append(c.diag("warning", msg, ("spec", "jalvPath")))
    return out


def _check_rig_devices(r: Loaded, devices: set[str], specs: dict, ref_sev: str) -> list[Diagnostic]:
    """A rig's `devices:`: each names a Device, and one of its presets. A
    Device known only by name (stored in the daemon) has its presets checked
    at apply, where the daemon sees it whole."""
    out = []
    for i, d in enumerate(r.resource.spec.devices):
        path = ("spec", "devices", i)
        if d.device not in devices:
            out.append(r.diag(ref_sev, f"no Device named {d.device!r}" + _close(d.device, devices), (*path, "device")))
        elif d.device in specs:
            presets = specs[d.device].presets
            if d.preset not in presets:
                have = f"; it has: {', '.join(presets)}" if presets else "; it has none (add 'presets:' to the Device)"
                out.append(r.diag("error", f"Device {d.device!r} has no preset {d.preset!r}" + have, (*path, "preset")))
    return out


@dataclass
class HostNames:
    names: set[str]  # every PluginHost a reference may name
    specs: dict[str, PluginHostSpec]  # the ones whose spec we can see
    default: str  # Config defaultHost, or the built-in host


def _check_rig(r: Loaded, devices: set[str], hosts: HostNames, ref_sev: str,
               apps: set[str] = frozenset()) -> list[Diagnostic]:
    rig: Rig = r.resource
    out: list[Diagnostic] = []
    ids: dict[str, int] = {}

    if rig.spec.host and rig.spec.host not in hosts.names:
        out.append(r.diag(ref_sev, f"no PluginHost named {rig.spec.host!r}" + _close(rig.spec.host, hosts.names),
                          ("spec", "host")))

    for i, p in enumerate(rig.spec.plugins):
        path = ("spec", "plugins", i)
        if p.id in ids:
            out.append(r.diag("error", f"duplicate plugin id {p.id!r} (also plugins[{ids[p.id]}])", (*path, "id")))
            continue
        ids[p.id] = i
        if p.id in devices:
            out.append(r.diag("error", f"plugin id {p.id!r} collides with a Device of the same name", (*path, "id")))
        if p.host and p.host not in hosts.names:
            out.append(r.diag(ref_sev, f"no PluginHost named {p.host!r}" + _close(p.host, hosts.names),
                              (*path, "host")))
        if p.app is not None:
            if p.app not in apps:
                out.append(r.diag(ref_sev, f"no App named {p.app!r}" + _close(p.app, apps), (*path, "app")))
            continue
        out.extend(_check_host_support(r, p, host_for(p, rig.spec, hosts.default), hosts, path))
        for sym, v in p.parameters.items():
            if isinstance(v, ParamMapping) and v.device and v.device not in devices:
                out.append(
                    r.diag(ref_sev, f"no Device named {v.device!r}" + _close(v.device, devices),
                           (*path, "parameters", sym, "device"))
                )

    app_ids = {p.id for p in rig.spec.plugins if p.app is not None}
    for j, conn in enumerate(rig.spec.connections.midi):
        try:
            src, dst = parse_endpoint(conn.from_), parse_endpoint(conn.to)
        except EndpointError:
            continue
        if dst.node in app_ids and src.node in ids:
            out.append(r.diag("error", f"{dst.node} is an app: its MIDI comes from Devices; MIDI from a plugin "
                              "into an app isn't supported yet", ("spec", "connections", "midi", j, "from")))
        if src.node in app_ids:
            out.append(r.diag("error", f"{src.node} is an app and has no MIDI outputs",
                              ("spec", "connections", "midi", j, "from")))

    edges: dict[str, set[str]] = {pid: set() for pid in ids}
    seen_edges: dict[tuple[str, str, str], int] = {}

    for section in SECTIONS:
        for j, conn in enumerate(getattr(rig.spec.connections, section)):
            cpath = ("spec", "connections", section, j)
            ends = {}
            for field, role in (("from", "source"), ("to", "sink")):
                fpath = (*cpath, field)
                raw = conn.from_ if field == "from" else conn.to
                try:
                    ep = parse_endpoint(raw)
                except EndpointError as e:
                    out.append(r.diag("error", str(e), fpath))
                    continue
                ends[field] = ep
                if ep.is_inline or ep.node in devices:
                    dp = parse_device_port(ep.port)
                    if dp is None:
                        out.append(
                            r.diag("error",
                                   f"{ep.port!r} is not a device port; use capture_<n>/playback_<n> "
                                   "(or _l/_r) for audio, midi_capture/midi_playback for MIDI", fpath)
                        )
                    elif dp.kind != section:
                        out.append(r.diag("error", f"{ep.port!r} is a {dp.kind} port but is listed under {section}", fpath))
                    elif dp.role != role:
                        want = "a capture port" if role == "source" else "a playback port"
                        out.append(r.diag("error", f"'{field}' needs {want}; {ep.port!r} goes the other way", fpath))
                elif ep.node not in ids:
                    out.append(
                        r.diag(ref_sev,
                               f"{ep.node!r} is not a plugin in this rig or a known Device"
                               + _close(ep.node, [*ids, *devices]), fpath)
                    )
            if len(ends) < 2:
                continue
            src, dst = ends["from"], ends["to"]
            key = (section, f"{src.node}:{src.port}", f"{dst.node}:{dst.port}")
            if key[1] == key[2]:
                out.append(r.diag("error", "a port can't connect to itself", cpath))
                continue
            if key in seen_edges:
                out.append(r.diag("warning", f"duplicate connection (same as {section}[{seen_edges[key]}])", cpath))
                continue
            seen_edges[key] = j
            if src.node in ids and dst.node in ids:
                edges[src.node].add(dst.node)

    for cycle in _find_cycles(edges, order=list(ids)):
        out.append(r.diag("error", "feedback loop: " + " → ".join(cycle), ("spec", "connections")))
    return out


def _check_host_support(r: Loaded, p, name: str, hosts: HostNames, path) -> list[Diagnostic]:
    """Can the plugin's host do what the plugin asks? Skipped when the host's
    spec isn't visible (offline, defined only in the daemon's store)."""
    spec = hosts.specs.get(name)
    if spec is None:
        return []
    caps = DRIVERS[spec.driver]
    if not caps.implemented:
        return []  # reported on the PluginHost itself
    out = []
    via = f"host {name!r} ({spec.driver})" if name != spec.driver else f"the {name} host"
    if p.format not in caps.formats:
        loads = ", ".join(sorted(caps.formats))
        hint = "a PluginHost with driver: carla can" if p.format in ("vst3", "vst2") else "no driver loads CLAP yet"
        out.append(r.diag("error", f"{via} can't load {p.format} plugins, only {loads}; pick another host "
                          f"with 'host:' ({hint})", (*path, p.format)))
    if p.preset and not caps.presets:
        out.append(r.diag("error", f"{via} can't load presets", (*path, "preset")))
    if p.ui and not caps.ui and spec.display != Display.never:
        out.append(r.diag("warning", f"{via} can't show plugin windows, so this plugin runs headless "
                          "(a PluginHost with driver: carla can)", (*path, "ui")))
    return out


def _find_cycles(edges: dict[str, set[str]], order: list[str]) -> list[list[str]]:
    """One representative cycle per strongly-connected loop, via DFS."""
    WHITE, GREY, BLACK = 0, 1, 2
    color = dict.fromkeys(edges, WHITE)
    stack: list[str] = []
    cycles: list[list[str]] = []
    reported: set[frozenset[str]] = set()

    def visit(n: str) -> None:
        color[n] = GREY
        stack.append(n)
        for m in sorted(edges[n], key=order.index):
            if color[m] == GREY:
                cyc = stack[stack.index(m):] + [m]
                key = frozenset(cyc)
                if key not in reported:
                    reported.add(key)
                    cycles.append(cyc)
            elif color[m] == WHITE:
                visit(m)
        stack.pop()
        color[n] = BLACK

    for n in order:
        if color[n] == WHITE:
            visit(n)
    return cycles


# --- tier 2 ----------------------------------------------------------------


def rig_bundles(result: LoadResult) -> list[Path]:
    """Local `bundle:` paths from every rig, resolved against their files."""
    out = []
    for r in result.of_kind("Rig"):
        for p in r.resource.spec.plugins:
            if p.bundle:
                out.append(resolve_bundle(r, p.bundle))
    return out


def resolve_bundle(r: Loaded, bundle: str) -> Path:
    return (r.base_dir / os.path.expanduser(bundle)).resolve()


def validate_environment(result: LoadResult, world: PluginWorld, context: LoadResult | None = None) -> list[Diagnostic]:
    """Tier 2 plugin checks. Hardware is checked by validate_hardware.
    `context` (the store merged with the input) is where hosts and Config
    are looked up, so a rig can use a PluginHost applied earlier."""
    from .apps import app_specs  # noqa: PLC0415

    ctx = context or result
    specs, default = host_specs(ctx), default_host(ctx)
    apps = app_specs(ctx)
    out: list[Diagnostic] = []
    for a in result.of_kind("App"):
        out.extend(_check_app_env(a))
    for r in result.of_kind("Rig"):
        out.extend(_check_rig_env(r, world, lambda p, rig=r.resource: _driver(specs, host_for(p, rig.spec, default)),
                                  apps))
    return out


def _check_app_env(a: Loaded) -> list[Diagnostic]:
    from .apps import executable_problem  # noqa: PLC0415

    spec = a.resource.spec
    out = [a.diag("info", "App is experimental: expect corner cases, and changes to the App schema; if this "
                  "instrument is also an LV2 or VST3 plugin, use that instead", (), tier=2)]
    if (why := executable_problem(spec.command)) is not None:
        out.append(a.diag("error", why, ("spec", "command", 0), tier=2))
    if spec.midi is not None and not any("{midi}" in arg for arg in spec.command):
        out.append(a.diag("info", "the command doesn't pass {midi}: fine for programs that open every MIDI "
                          "input themselves (like Helm); r7s finds their inputs by process", ("spec", "command"),
                          tier=2))
    return out


def _driver(specs: dict[str, PluginHostSpec], host: str) -> str | None:
    spec = specs.get(host)
    return spec.driver if spec else None


def used_device_sides(resources: LoadResult) -> dict[str, set[str]]:
    """Device alias -> sides rigs use: capture, playback, midi_capture,
    midi_playback, and cc (a CC mapping reads the device's MIDI inputs)."""
    used: dict[str, set[str]] = {}
    for r in resources.of_kind("Rig"):
        spec = r.resource.spec
        for c in [*spec.connections.audio, *spec.connections.midi]:
            for raw in (c.from_, c.to):
                try:
                    ep = parse_endpoint(raw)
                except EndpointError:
                    continue
                dp = parse_device_port(ep.port)
                if dp is None or ep.is_inline:
                    continue
                side = "capture" if dp.role == "source" else "playback"
                used.setdefault(ep.node, set()).add(side if dp.kind == "audio" else f"midi_{side}")
        for p in spec.plugins:
            for v in p.parameters.values():
                if isinstance(v, ParamMapping) and v.cc is not None and v.device:
                    used.setdefault(v.device, set()).add("cc")
        for d in spec.devices:
            used.setdefault(d.device, set()).add("preset")
    return used


def validate_hardware(incoming: LoadResult, combined: LoadResult, hw, hw_error: str | None = None) -> list[Diagnostic]:
    """Warnings (never errors) about the hardware the change touches.

    Checks incoming Devices, plus stored Devices an incoming Rig uses, and
    only the sides some rig uses. Hardware can be plugged in later; the rig
    waits for it.
    """
    used = used_device_sides(combined)
    touched = {r.name for r in incoming.of_kind("Device")} | set(used_device_sides(incoming))
    devices = [r for r in combined.of_kind("Device") if r.name in touched]
    if not devices:
        return []
    if hw is None:
        return [Diagnostic("warning", f"can't check hardware: {hw_error or 'unavailable'}", tier=2)]
    out = []
    for r in devices:
        s = r.resource.spec
        res = hw.resolve_spec(s)
        sides = used.get(r.name, set())
        if "device" in res.errors:
            out.append(r.diag("warning", res.errors["device"] + "; connections will wait for it",
                              ("spec", s.bus), tier=2))
            continue
        for side in ("capture", "playback"):
            if side in sides and side in res.errors:
                out.append(r.diag("warning", res.errors[side], ("spec", side), tier=2))
        if "preset" in sides and res.midi is not None and not res.midi.get("playback"):
            out.append(r.diag("warning", f"{res.label} has no MIDI input to send its preset to",
                              ("spec", s.bus), tier=2))
        for side, word in (("midi_capture", "inputs"), ("midi_playback", "outputs")):
            if side not in sides and not (side == "midi_capture" and "cc" in sides):
                continue
            ports = (res.midi or {}).get(side.removeprefix("midi_"))
            if res.midi is None:
                out.append(r.diag("warning", res.midi_error or f"MIDI ports of {res.label} are unknown",
                                  ("spec", s.bus), tier=2))
                break
            if not ports:
                why = "CC mappings and MIDI connections" if side == "midi_capture" else "MIDI connections"
                out.append(r.diag("warning", f"{res.label} has no MIDI {word}; {why} from it won't work",
                                  ("spec", s.bus), tier=2))
    return out


def _d(r: Loaded, sev: str, msg: str, path) -> Diagnostic:
    return r.diag(sev, msg, path, tier=2)


def _check_rig_env(r: Loaded, world: PluginWorld, driver_of=lambda p: None, apps=None) -> list[Diagnostic]:
    from .apps import app_plugin  # noqa: PLC0415

    rig: Rig = r.resource
    out: list[Diagnostic] = []
    resolved: dict[str, Plugin] = {}

    for i, p in enumerate(rig.spec.plugins):
        path = ("spec", "plugins", i)
        if p.app is not None:
            spec = (apps or {}).get(p.app)
            if spec is not None:  # a missing App is reported by tier 1
                resolved[p.id] = app_plugin(p.app, spec)
                if p.preset is not None and p.preset not in spec.presets:
                    have = sorted(spec.presets)
                    hint = _close(p.preset, set(have)) or (f"; it has {', '.join(have)}" if have
                                                           else "; it defines no presets")
                    out.append(_d(r, "error", f"App {p.app!r} has no preset {p.preset!r}{hint}", (*path, "preset")))
            continue
        if p.format in ("vst3", "vst2"):
            driver = driver_of(p)
            if driver is not None and p.format not in DRIVERS[driver].formats:
                continue  # tier 1 reported it; don't probe a plugin nothing will load
            plugin, why = world.find_vst(getattr(p, p.format), p.format)
            if plugin is None:
                out.append(_d(r, "error", why, (*path, p.format)))
                continue
            resolved[p.id] = plugin
            if p.preset and p.format == "vst2":
                out.extend(_check_vst2_preset(r, plugin, p.preset, (*path, "preset")))
            elif p.preset:
                out.extend(_check_vst3_preset(r, plugin, p.preset, (*path, "preset")))
            if p.ui and not plugin.has_ui:
                out.append(_d(r, "warning", f"{plugin.name} has no native window; ui: true does nothing",
                              (*path, "ui")))
            for sym, v in p.parameters.items():
                out.extend(_check_param(r, (*path, "parameters", sym), plugin, sym, v))
            continue
        if p.format != "lv2":
            continue
        if p.bundle:
            bpath = resolve_bundle(r, p.bundle)
            if not (bpath / "manifest.ttl").is_file():
                out.append(_d(r, "error", f"bundle {str(bpath)!r} not found (no manifest.ttl)", (*path, "bundle")))
                continue
        plugin = world.get(p.lv2)
        if plugin is None:
            hint = world.suggest(p.lv2)
            msg = f"plugin {p.lv2!r} is not installed in the plugin paths"
            if hint:
                msg += f"; did you mean {hint[0]!r}?"
            else:
                msg += " (" + ", ".join(world.paths) + ")"
            out.append(_d(r, "error", msg, (*path, "lv2")))
            continue
        if p.bundle and Path(plugin.bundle) != resolve_bundle(r, p.bundle):
            out.append(
                _d(r, "error", f"bundle {p.bundle!r} doesn't provide {p.lv2!r}", (*path, "bundle"))
            )
            continue
        resolved[p.id] = plugin
        driver = driver_of(p)
        if p.ui and not plugin.has_ui and driver is not None and DRIVERS[driver].ui:
            out.append(_d(r, "warning", f"{plugin.name} has no native window; ui: true does nothing", (*path, "ui")))
        if driver == "carla":
            out.extend(_check_carla_ports(r, plugin, path))
        if p.preset:
            preset, why = world.find_preset(p.lv2, p.preset)
            if preset is None:
                out.append(_d(r, "error", why, (*path, "preset")))
            elif preset.error:
                out.append(_d(r, "error", f"preset {p.preset!r} can't be read: {preset.error}", (*path, "preset")))
            elif driver == "carla" and not preset.label:
                out.append(_d(r, "error", f"preset {p.preset!r} has no label, and Carla loads presets by name",
                              (*path, "preset")))
            elif driver == "jalv" and preset.path is None and not PRESET_URI_RE.match(preset.uri):
                out.append(_d(r, "error", f"preset URI {preset.uri!r} has characters jalv's console can't take",
                              (*path, "preset")))
        for sym, v in p.parameters.items():
            out.extend(_check_param(r, (*path, "parameters", sym), plugin, sym, v))

    for section in SECTIONS:
        for j, conn in enumerate(getattr(rig.spec.connections, section)):
            for field, direction in (("from", "output"), ("to", "input")):
                raw = conn.from_ if field == "from" else conn.to
                try:
                    ep = parse_endpoint(raw)
                except EndpointError:
                    continue  # tier 1 reported it
                plugin = resolved.get(ep.node)
                if plugin is None:
                    continue
                fpath = ("spec", "connections", section, j, field)
                port = plugin.port(ep.port)
                ok_types = ("audio", "cv") if section == "audio" else ("midi",)
                if port is None:
                    candidates = [
                        q.symbol for q in plugin.ports if q.direction == direction and q.type in ok_types
                    ]
                    msg = f"{plugin.name} has no port {ep.port!r}"
                    if candidates:
                        msg += f"; {section} {direction}s: {', '.join(candidates)}"
                    else:
                        msg += f"; it has no {section} {direction}s"
                    out.append(_d(r, "error", msg, fpath))
                    continue
                if port.type not in ok_types:
                    out.append(
                        _d(r, "error",
                           f"{ep.node}:{port.symbol} is {_a(port.type)} {port.direction}; "
                           f"{section} connections need {_a(section)} port", fpath)
                    )
                elif port.direction != direction:
                    out.append(
                        _d(r, "error",
                           f"'{field}' needs an {direction}; {ep.node}:{port.symbol} is an {port.direction}", fpath)
                    )
    return out


def _check_vst2_preset(r: Loaded, plugin: Plugin, ref: str, path) -> list[Diagnostic]:
    """A file that parses and is this plugin's, or one of its programs."""
    from . import fxp  # noqa: PLC0415

    found, _program, why = fxp.find(ref, plugin.maker, plugin.name, plugin.programs)
    if why is not None:
        return [_d(r, "error", why, path)]
    if found is None:
        return []  # a program: the plugin has it
    try:
        preset = fxp.read(found)
    except fxp.PresetError as e:
        return [_d(r, "error", f"preset {ref!r} ({found}): {e}", path)]
    if plugin.unique_id and preset.fx_id != plugin.unique_id:
        return [_d(r, "error", f"preset {ref!r} ({found}) is for another plugin (ID {fxp.id_text(preset.fx_id)}, "
                   f"{plugin.name} is {fxp.id_text(plugin.unique_id)})", path)]
    return []


def _check_vst3_preset(r: Loaded, plugin: Plugin, ref: str, path) -> list[Diagnostic]:
    from . import vstpreset  # noqa: PLC0415

    found, why = vstpreset.find(ref, plugin.maker, plugin.name)
    if found is None:
        return [_d(r, "error", why, path)]
    try:
        preset = vstpreset.read(found)
    except vstpreset.PresetError as e:
        return [_d(r, "error", f"preset {ref!r} ({found}): {e}", path)]
    if plugin.class_id and preset.class_id != plugin.class_id:
        return [_d(r, "error", f"preset {ref!r} ({found}) is for another plugin (class {preset.class_id}, "
                   f"{plugin.name} is {plugin.class_id})", path)]
    return []


def _check_carla_ports(r: Loaded, plugin: Plugin, path) -> list[Diagnostic]:
    """Carla names JACK ports by port name, not symbol: two ports with the
    same name couldn't both be wired."""
    seen: dict[str, str] = {}
    out = []
    for q in plugin.ports:
        if q.type not in ("audio", "cv", "midi"):
            continue
        name = jack_port_name("carla", plugin, q)
        if name in seen:
            out.append(_d(r, "error", f"{plugin.name}'s ports {seen[name]!r} and {q.symbol!r} would both be "
                          f"named {name!r} in Carla; run it on a jalv host", path))
        seen.setdefault(name, q.symbol)
    return out


def _fmt(x: float) -> str:
    return f"{x:g}"


def _range_str(port: Port) -> str:
    lo = "-inf" if port.minimum is None else _fmt(port.minimum)
    hi = "inf" if port.maximum is None else _fmt(port.maximum)
    unit = f" {port.unit}" if port.unit else ""
    return f"[{lo} .. {hi}{unit}]"


def _check_param(r: Loaded, path, plugin: Plugin, sym: str, v) -> list[Diagnostic]:
    port = plugin.port(sym)
    if port is None:
        controls = [p.symbol for p in plugin.ports if p.is_control_input]
        return [_d(r, "error", f"{plugin.name} has no parameter {sym!r}" + _close(sym, controls), path)]
    if not port.is_control_input:
        return [_d(r, "error", f"{sym!r} is {_a(port.type)} {port.direction}, not a control input", path)]

    out = []
    initial = param_initial(v)
    if initial is not None:
        vpath = (*path, "value") if isinstance(v, ParamMapping) else path
        if (msg := check_value(port, initial)) is not None:
            out.append(_d(r, "error", msg, vpath))
    if isinstance(v, ParamMapping) and v.cc is not None:
        for bound in ("min", "max"):
            b = getattr(v, bound)
            if b is not None and not _in_range(port, b):
                out.append(_d(r, "error", f"CC {bound} {_fmt(b)} is outside {sym} {_range_str(port)}", (*path, bound)))
    return out


def _in_range(port: Port, x: float) -> bool:
    if port.minimum is not None and x < port.minimum - EPS:
        return False
    if port.maximum is not None and x > port.maximum + EPS:
        return False
    return True


def check_value(port: Port, v) -> str | None:
    """Why `v` isn't a valid value for `port`, or None if it is."""
    if isinstance(v, bool):
        if port.toggled or (port.minimum == 0 and port.maximum == 1):
            return None
        return f"{port.symbol} is not a toggle; give a number in {_range_str(port)}"
    if isinstance(v, str):
        if not port.scale_points:
            return f"{port.symbol} takes a number in {_range_str(port)}; labels only work on ports with named values"
        if scale_point_value(port, v) is None:
            labels = ", ".join(s.label for s in port.scale_points)
            return f"{v!r} is not a value of {port.symbol}; choose one of: {labels}"
        return None
    x = float(v)
    if not math.isfinite(x):
        return f"{port.symbol} must be a finite number"
    if not _in_range(port, x):
        return f"{_fmt(x)} is outside {port.symbol} {_range_str(port)}"
    if port.integer and abs(x - round(x)) > EPS:
        return f"{port.symbol} takes whole numbers; got {_fmt(x)}"
    if port.enumeration and port.scale_points and not any(abs(s.value - x) <= EPS for s in port.scale_points):
        choices = ", ".join(f"{s.label} ({_fmt(s.value)})" for s in port.scale_points)
        return f"{_fmt(x)} is not a value of {port.symbol}; choose one of: {choices}"
    return None


def scale_point_value(port: Port, label: str) -> float | None:
    for s in port.scale_points:
        if s.label == label:
            return s.value
    folded = label.casefold()
    for s in port.scale_points:
        if s.label.casefold() == folded:
            return s.value
    return None
