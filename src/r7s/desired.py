"""Desired runtime state: what should be running and wired, given the store.

Pure: inputs are validated resources, plugin metadata, and a hardware
snapshot; the output says which plugin instances should exist with which
parameter values, and which JACK edges should exist (or why they can't yet).
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field

from . import fxp, vstpreset
from .backend.base import InstanceSpec
from .endpoints import EndpointError, parse_device_port, parse_endpoint
from .hosts import DRIVERS, default_host, host_for, host_specs, jack_port_name
from .hw.inventory import Hardware
from .hw.resolve import DeviceResolution
from .loader import LoadResult
from .lv2.model import Plugin
from .lv2.world import PluginWorld
from .schema import APP_HOST, Device, Display, ParamMapping, Rig, param_initial
from .validate import SECTIONS, scale_point_value


@dataclass
class DesiredPlugin:
    spec: InstanceSpec
    params: dict[str, float]  # every control input: spec value or plugin default
    explicit: set[str] = field(default_factory=set)  # symbols set in the Rig
    plugin: Plugin | None = None
    # What the plugin holds right after launch: preset values over defaults.
    baseline: dict[str, float] = field(default_factory=dict)
    preset_label: str | None = None
    cc: dict[str, ParamMapping] = field(default_factory=dict)  # symbol -> CC mapping
    driver: str = "jalv"  # the host's driver: it decides JACK port names
    window: bool = False  # open its native window (ui: true, on a host that has windows)
    windows_possible: bool = False  # the host could show one (driver has windows, display isn't never)
    # Apps: MIDI a preset sends after each start (not part of the instance:
    # changing it doesn't restart the program), and how long to wait first.
    app_preset_midi: tuple[bytes, ...] = ()
    app_preset_delay: float = 0.0
    app_preset_note: str = ""

    def jack_port(self, symbol: str) -> str:
        """Full JACK name of one of this plugin's ports, given its LV2 symbol."""
        port = self.plugin.port(symbol) if self.plugin else None
        short = jack_port_name(self.driver, self.plugin, port) if port else symbol
        return f"{self.spec.client}:{short}"

    def launch_params(self) -> dict[str, float]:
        """Values to pass with -c: explicit ones and anything that differs from
        what the plugin will hold anyway (its defaults, or its preset)."""
        out = {}
        for sym, v in self.params.items():
            base = self.baseline.get(sym)
            if sym in self.explicit or base is None or abs(base - v) > 1e-9:
                out[sym] = v
        return out


@dataclass
class DesiredEdge:
    section: str
    index: int
    raw_from: str
    raw_to: str
    src: str | None = None  # JACK port names, once resolvable
    dst: str | None = None
    reason: str | None = None  # why it can't be resolved
    # MIDI into an app goes over the ALSA sequencer, not JACK: the source's
    # sequencer address, and the app's plugin id (src/dst stay None).
    seq_src: tuple[int, int] | None = None
    app: str | None = None

    @property
    def resolved(self) -> bool:
        if self.app is not None:
            return self.seq_src is not None
        return self.src is not None and self.dst is not None


@dataclass(frozen=True)
class DesiredDevicePreset:
    """A hardware Device's preset the active rig picks (docs/DESIGN.md,
    Device presets): where to send it, or why it can't be sent yet."""

    device: str
    preset: str
    messages: tuple[bytes, ...]
    delay: float
    note: str  # "program 21", for events
    dest: tuple[int, int] | None  # the device's first MIDI input, while it's there
    waiting: str | None = None  # why dest is None


@dataclass
class Desired:
    rig: str | None = None
    generation: int | None = None
    plugins: dict[str, DesiredPlugin] = field(default_factory=dict)
    edges: list[DesiredEdge] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    devices: dict[str, DeviceResolution] = field(default_factory=dict)
    device_presets: dict[str, DesiredDevicePreset] = field(default_factory=dict)


def to_float(plugin: Plugin, symbol: str, value) -> float | None:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, str):
        port = plugin.port(symbol)
        return scale_point_value(port, value) if port else None
    return float(value)


def resolve_devices(
    resources: LoadResult, hw: Hardware | None, hw_error: str | None
) -> dict[str, DeviceResolution]:
    out = {}
    for r in resources.of_kind("Device"):
        d: Device = r.resource
        if hw is None:
            out[r.name] = DeviceResolution(errors={"device": hw_error or "hardware state unknown"})
        else:
            s = d.spec
            out[r.name] = hw.resolve_spec(s)
    return out


def _device_presets(rig: Rig, resources: LoadResult,
                    resolved: dict[str, DeviceResolution]) -> dict[str, DesiredDevicePreset]:
    from .apps import describe_preset, preset_messages  # noqa: PLC0415

    specs = {r.name: r.resource.spec for r in resources.of_kind("Device")}
    out = {}
    for d in rig.spec.devices:
        spec = specs.get(d.device)
        preset = spec.presets.get(d.preset) if spec else None
        if spec is None or preset is None:
            continue  # validation reports it
        res = resolved.get(d.device)
        dest, waiting = None, None
        if res is None or not res.present:
            waiting = (res.errors.get("device") if res else None) or "not connected"
        elif res.midi is None:
            waiting = res.midi_error or "its MIDI ports are unknown"
        elif not res.midi.get("playback"):
            waiting = f"{res.label} has no MIDI input"
        else:
            dest = res.midi["playback"][0].seq.address
        out[d.device] = DesiredDevicePreset(d.device, d.preset, preset_messages(preset), spec.preset_delay,
                                            describe_preset(preset), dest, waiting)
    return out


def compute_desired(
    resources: LoadResult,
    world: PluginWorld,
    hw: Hardware | None,
    hw_error: str | None = None,
    jack_ports: Collection[str] | None = None,
    generations: dict[str, int] | None = None,
) -> Desired:
    desired = Desired(devices=resolve_devices(resources, hw, hw_error))
    actives = resources.of_kind("ActiveRig")
    if not actives:
        return desired
    rig_name = actives[0].resource.spec.rig
    rigs = {r.name: r for r in resources.of_kind("Rig")}
    if rig_name not in rigs:
        desired.errors.append(f"ActiveRig points at Rig {rig_name!r}, which doesn't exist")
        return desired
    desired.rig = rig_name
    desired.generation = (generations or {}).get(rig_name)
    rig: Rig = rigs[rig_name].resource
    hosts = host_specs(resources)
    fallback = default_host(resources)

    from .apps import app_plugin, app_specs, describe_preset, preset_messages  # noqa: PLC0415

    desired.device_presets = _device_presets(rig, resources, desired.devices)
    apps = app_specs(resources)
    for p in rig.spec.plugins:
        if p.app is not None:
            aspec = apps.get(p.app)
            if aspec is None:
                desired.errors.append(f"{p.id}: no App named {p.app!r}")
                continue
            preset = aspec.presets.get(p.preset) if p.preset is not None else None
            if p.preset is not None and preset is None:
                desired.errors.append(f"{p.id}: App {p.app!r} has no preset {p.preset!r}")
                continue
            spec = InstanceSpec(id=p.id, uri=f"app:{p.app}", host=APP_HOST, format="app",
                                command=tuple(aspec.command) + tuple(preset.args if preset else ()),
                                env=tuple(sorted(aspec.env.items())),
                                stop_timeout=aspec.stop_timeout, midi=aspec.midi is not None)
            # An app's window is the program: ui (default true) starts it with the rig.
            desired.plugins[p.id] = DesiredPlugin(
                spec=spec, params={}, plugin=app_plugin(p.app, aspec), driver="app",
                window=p.ui is not False, windows_possible=True,
                preset_label=p.preset,
                app_preset_midi=preset_messages(preset) if preset else (),
                app_preset_delay=aspec.preset_delay,
                app_preset_note=describe_preset(preset) if preset else "")
            continue
        host = host_for(p, rig.spec, fallback)
        if host not in hosts:
            desired.errors.append(f"{p.id}: no PluginHost named {host!r}")
            continue
        hspec = hosts[host]
        caps = DRIVERS[hspec.driver]
        if p.format not in caps.formats:
            desired.errors.append(f"{p.id}: host {host} ({hspec.driver}) can't load {p.format} plugins")
            continue
        vst3_preset = None  # a .vstpreset or .fxp/.fxb file
        program = None  # a VST2's own program, by name
        if p.format in ("vst3", "vst2"):
            plugin, why = world.find_vst(getattr(p, p.format), p.format)
            if plugin is None:
                desired.errors.append(f"{p.id}: {why}")
                continue
            if p.preset and p.format == "vst2":
                vst3_preset, program, why = fxp.find(p.preset, plugin.maker, plugin.name, plugin.programs)
                if why is not None:
                    desired.errors.append(f"{p.id}: {why}")
                    continue
            elif p.preset:
                vst3_preset, why = vstpreset.find(p.preset, plugin.maker, plugin.name)
                if vst3_preset is None:
                    desired.errors.append(f"{p.id}: {why}")
                    continue
        else:
            plugin = world.get(p.lv2)
            if plugin is None:
                desired.errors.append(f"{p.id}: plugin {p.lv2!r} is no longer installed")
                continue
        # A VST3 preset's values are inside its state, unknown to r7s: leave
        # every parameter the rig doesn't set to the preset.
        params: dict[str, float] = {} if (vst3_preset or program) else {
            q.symbol: q.default for q in plugin.ports if q.is_control_input and q.default is not None
        }
        preset = None
        if p.preset and p.format == "lv2":
            preset, why = world.find_preset(p.lv2, p.preset)
            if preset is None or preset.error:
                desired.errors.append(f"{p.id}: {why or preset.error}")
                continue
            if hspec.driver == "carla" and not preset.label:
                desired.errors.append(f"{p.id}: preset {p.preset!r} has no label, and Carla loads presets by name")
                continue
            controls = {q.symbol for q in plugin.ports if q.is_control_input}
            params.update({s: v for s, v in preset.port_values.items() if s in controls})
        baseline = dict(params)
        explicit = set()
        cc = {}
        for sym, v in p.parameters.items():
            if isinstance(v, ParamMapping) and v.cc is not None:
                cc[sym] = v
            initial = param_initial(v)
            if initial is None:
                continue
            f = to_float(plugin, sym, initial)
            if f is not None:
                params[sym] = f
                explicit.add(sym)
        # `ui` isn't part of the instance: windows open and close live.
        if hspec.driver == "carla":
            spec = InstanceSpec(id=p.id, uri=plugin.uri, host=host, bundle=p.bundle,
                                preset_label=preset.label if preset else program, format=plugin.format,
                                preset_path=str(vst3_preset) if vst3_preset else None,
                                platform=plugin.platform)
        else:
            spec = InstanceSpec(
                id=p.id, uri=p.lv2, host=host, bundle=p.bundle,
                preset_path=preset.path if preset else None,
                preset_uri=preset.uri if preset and not preset.path else None,
            )
        possible = caps.ui and hspec.display != Display.never and plugin.has_ui
        desired.plugins[p.id] = DesiredPlugin(
            spec=spec, params=params, explicit=explicit, plugin=plugin, cc=cc, baseline=baseline,
            preset_label=(preset.label or preset.uri) if preset else (p.preset if (vst3_preset or program) else None),
            driver=hspec.driver, window=bool(p.ui) and possible, windows_possible=possible,
        )

    inline_cache: dict[str, DeviceResolution] = {}

    def seq_end(raw: str) -> tuple[tuple[int, int] | None, str | None]:
        """A Device's MIDI capture port as a sequencer address (into an app)."""
        try:
            ep = parse_endpoint(raw)
        except EndpointError as e:
            return None, str(e)
        dp = parse_device_port(ep.port)
        res = desired.devices.get(ep.node) if not ep.is_inline else None
        if dp is None or dp.kind != "midi" or res is None:
            return None, f"{raw}: an app's MIDI comes from a Device's midi_capture port"
        addr, err = res.seq_source(dp.index, ep.port)
        return addr, (f"{ep.node}: {err}" if err else None)

    def end(raw: str) -> tuple[str | None, str | None]:
        try:
            ep = parse_endpoint(raw)
        except EndpointError as e:
            return None, str(e)
        if ep.node in desired.plugins:
            return desired.plugins[ep.node].jack_port(ep.port), None
        if any(pp.id == ep.node for pp in rig.spec.plugins):
            return None, f"plugin {ep.node!r} isn't running"
        dp = parse_device_port(ep.port)
        if dp is None:
            return None, f"{ep.port!r} is not a device port"
        if ep.is_inline:
            res = inline_cache.get(ep.node)
            if res is None:
                res = (
                    hw.resolve(ep.inline_bus, ep.inline_id)
                    if hw is not None
                    else DeviceResolution(errors={"device": hw_error or "hardware state unknown"})
                )
                inline_cache[ep.node] = res
        else:
            res = desired.devices.get(ep.node)
            if res is None:
                return None, f"no Device named {ep.node!r}"
        name, err = res.jack_port(dp, ep.port, jack_ports)
        return name, (f"{ep.node}: {err}" if err else None)

    for section in SECTIONS:
        for i, c in enumerate(getattr(rig.spec.connections, section)):
            edge = DesiredEdge(section, i, c.from_, c.to)
            try:
                to_node = parse_endpoint(c.to).node
            except EndpointError:
                to_node = None
            target = desired.plugins.get(to_node) if to_node else None
            if section == "midi" and target is not None and target.driver == "app":
                edge.app = to_node
                edge.seq_src, edge.reason = seq_end(c.from_)
                desired.edges.append(edge)
                continue
            edge.src, e1 = end(c.from_)
            edge.dst, e2 = end(c.to)
            edge.reason = e1 or e2
            desired.edges.append(edge)
    return desired


def cc_routes(desired: Desired) -> tuple[list, list[str]]:
    """(routes, problems) for every CC mapping in the active rig."""
    from .midi_cc import route_for  # noqa: PLC0415

    routes, problems = [], []
    for pid, want in desired.plugins.items():
        for sym, m in want.cc.items():
            port = want.plugin.port(sym) if want.plugin else None
            res = desired.devices.get(m.device)
            if port is None:
                continue  # admission already rejected unknown parameters
            if res is None:
                problems.append(f"{pid}.{sym}: no Device named {m.device!r}")
                continue
            sources = res.seq_sources()
            if not sources:
                why = res.errors.get("device") or res.midi_error or f"{res.label or m.device} has no MIDI inputs"
                problems.append(f"{pid}.{sym}: CC {m.cc} from {m.device}: {why}")
                continue
            for src in sources:
                routes.append(route_for(port, src, m.cc, m.channel, pid, m.min, m.max))
    return routes, problems
