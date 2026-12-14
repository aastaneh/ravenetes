"""r7s/v1 resource schema."""

from __future__ import annotations

import re
from enum import Enum
from typing import Annotated, Any, ClassVar, Literal, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StrictBool,
    Tag,
    field_validator,
    model_validator,
)

API_VERSION = "r7s/v1"

NAME_RE = r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"
PLUGIN_ID_RE = r"^[a-z0-9]([-_a-z0-9]*[a-z0-9])?$"
HWID_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{4}$")
ALSA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,31}$")  # ALSA card id (/proc/asound/cards)

Name = Annotated[str, Field(pattern=NAME_RE, max_length=63)]
PluginId = Annotated[str, Field(pattern=PLUGIN_ID_RE, max_length=48)]  # JACK names: "r7s-" + id <= 63


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# --- parameter values ----------------------------------------------------

# Tags used by the parameter-value discriminator. They show up in pydantic
# error locations; the loader strips them so paths stay readable.
VALUE_TAGS = frozenset({"mapping", "bool", "number", "label"})


def _scalar_tag(v: Any) -> str | None:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "label"
    return None


def _value_tag(v: Any) -> str | None:
    if isinstance(v, dict) or isinstance(v, ParamMapping):
        return "mapping"
    return _scalar_tag(v)


Scalar = Annotated[
    Union[
        Annotated[StrictBool, Tag("bool")],
        Annotated[float, Tag("number")],
        Annotated[str, Tag("label")],
    ],
    Discriminator(
        _scalar_tag,
        custom_error_type="invalid_value",
        custom_error_message="expected a number, a boolean, or a scale-point label",
    ),
]


class ParamMapping(Model):
    """Long form of a parameter: initial value and/or a MIDI CC mapping."""

    value: Scalar | None = None
    cc: Annotated[int, Field(ge=0, le=127)] | None = None
    channel: Annotated[int, Field(ge=1, le=16)] | None = None
    device: Name | None = None
    min: float | None = None
    max: float | None = None

    @model_validator(mode="after")
    def _check(self) -> ParamMapping:
        if self.cc is None:
            stray = [f for f in ("channel", "device", "min", "max") if getattr(self, f) is not None]
            if stray:
                verb = "applies" if len(stray) == 1 else "apply"
                raise ValueError(f"{', '.join(stray)} only {verb} to a CC mapping; add 'cc'")
            if self.value is None:
                raise ValueError("set 'value', 'cc', or both")
        elif self.device is None:
            raise ValueError("a CC mapping needs 'device' (a Device alias)")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must be <= max")
        return self


ParamValue = Annotated[
    Union[
        Annotated[ParamMapping, Tag("mapping")],
        Annotated[StrictBool, Tag("bool")],
        Annotated[float, Tag("number")],
        Annotated[str, Tag("label")],
    ],
    Discriminator(
        _value_tag,
        custom_error_type="invalid_value",
        custom_error_message="expected a number, a boolean, a scale-point label, or a mapping",
    ),
]


def param_initial(v: ParamValue) -> bool | float | str | None:
    return v.value if isinstance(v, ParamMapping) else v


# --- Device --------------------------------------------------------------


MidiByte = Annotated[int, Field(ge=0, le=127)]


class MidiPreset(Model):
    """A named sound picked with MIDI: a Device's (hardware synth) or, with
    `args` added, an App's. Sent in order: bank, program, CCs, raw."""

    channel: int = Field(1, ge=1, le=16)
    bank: int | None = Field(None, ge=0, le=16383)  # CC 0 (MSB) and CC 32 (LSB)
    program: MidiByte | None = None
    cc: dict[MidiByte, MidiByte] = Field(default_factory=dict)  # in the order written
    midi: list[str] = Field(default_factory=list)  # raw messages, as hex

    EMPTY: ClassVar[str] = "a preset needs at least one of 'program', 'bank', 'cc' or 'midi'"

    @field_validator("midi")
    @classmethod
    def _hex(cls, v: list[str]) -> list[str]:
        for msg in v:
            try:
                data = bytes.fromhex(msg)
            except ValueError:
                raise ValueError(f"{msg!r} isn't MIDI bytes in hex (like \"B0 4A 28\")") from None
            if not data or data[0] < 0x80:
                raise ValueError(f"{msg!r} doesn't start with a MIDI status byte (80-FF)")
        return v

    @model_validator(mode="after")
    def _something(self) -> MidiPreset:
        if not self.has_content:
            raise ValueError(self.EMPTY)
        return self

    @property
    def sends_midi(self) -> bool:
        return self.bank is not None or self.program is not None or bool(self.cc) or bool(self.midi)

    @property
    def has_content(self) -> bool:
        return self.sends_midi


class DeviceSpec(Model):
    usb: str | None = None
    pci: str | None = None
    alsa: str | None = None  # ALSA card id, for HATs/onboard/virtual cards
    serial: str | None = None
    # Pick one endpoint when the device has several (e.g. "Speaker", "HDMI1").
    capture: str | None = None
    playback: str | None = None
    # A hardware synth's named sounds, sent to its MIDI input when a rig picks one.
    presets: dict[Name, MidiPreset] = Field(default_factory=dict)
    preset_delay: float = Field(1.0, alias="presetDelay", ge=0, le=60)

    @field_validator("usb", "pci")
    @classmethod
    def _hwid(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip().lower()
        if not HWID_RE.match(v):
            raise ValueError("expected vendor:product as two 4-digit hex IDs, e.g. '1235:8210'")
        return v

    @field_validator("alsa")
    @classmethod
    def _alsa_id(cls, v: str | None) -> str | None:
        if v is not None and not ALSA_ID_RE.match(v):
            raise ValueError("expected an ALSA card id from /proc/asound/cards, e.g. 'pisound'")
        return v

    @model_validator(mode="after")
    def _one_bus(self) -> DeviceSpec:
        if sum(x is not None for x in (self.usb, self.pci, self.alsa)) != 1:
            raise ValueError("set exactly one of 'usb', 'pci', or 'alsa'")
        if self.serial is not None and self.usb is None:
            raise ValueError("'serial' only applies to usb devices")
        return self

    @property
    def bus(self) -> str:
        return "usb" if self.usb else "pci" if self.pci else "alsa"

    @property
    def hwid(self) -> str:
        return self.usb or self.pci or self.alsa  # type: ignore[return-value]


# --- Rig -----------------------------------------------------------------

PLUGIN_FORMATS = ("lv2", "vst3", "vst2", "clap", "app")


class PluginSpec(Model):
    id: PluginId
    host: Name | None = None  # PluginHost; overrides the Rig's host
    lv2: str | None = None
    vst3: str | None = None
    vst2: str | None = None  # a VST2's file name without .so/.dll, or a path
    clap: str | None = None
    app: Name | None = None  # an App resource: a standalone program, not a plugin
    bundle: str | None = None
    # A preset of this plugin, by label or URI: restores state that isn't a
    # simple control (sample paths, kits, IRs); values in `parameters` win.
    preset: str | None = None
    ui: bool | None = None
    parameters: dict[str, ParamValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _one_format(self) -> PluginSpec:
        set_ = [f for f in PLUGIN_FORMATS if getattr(self, f)]
        if len(set_) != 1:
            raise ValueError("set exactly one of 'lv2', 'vst3', 'vst2', 'clap' (plugins) or 'app' (an App)")
        if self.app is not None:
            if self.host is not None:
                raise ValueError("an app doesn't run on a PluginHost; remove 'host'")
            if self.parameters:
                raise ValueError("apps have no 'parameters'; they're controlled over MIDI (a preset can set their sound)")
        if self.bundle is not None and self.lv2 is None:
            raise ValueError("'bundle' only applies to lv2 plugins")
        if self.preset is not None and self.clap is not None:
            raise ValueError("'preset' only applies to lv2, vst3 and vst2 plugins, and apps")
        return self

    @property
    def format(self) -> str:
        return next(f for f in PLUGIN_FORMATS if getattr(self, f))

    @property
    def ref(self) -> str:
        return getattr(self, self.format)


class Connection(Model):
    from_: str = Field(alias="from")
    to: str


class Connections(Model):
    audio: list[Connection] = Field(default_factory=list)
    midi: list[Connection] = Field(default_factory=list)


class RigDevice(Model):
    """A hardware Device this rig sets up: which of its presets to load."""

    device: Name
    preset: Name


class RigSpec(Model):
    host: Name | None = None  # PluginHost for plugins that don't set their own
    plugins: list[PluginSpec] = Field(default_factory=list)
    connections: Connections = Field(default_factory=Connections)
    devices: list[RigDevice] = Field(default_factory=list)

    @field_validator("devices")
    @classmethod
    def _each_device_once(cls, v: list[RigDevice]) -> list[RigDevice]:
        names = [d.device for d in v]
        if (twice := sorted({n for n in names if names.count(n) > 1})):
            raise ValueError(f"each device can be listed once: {', '.join(twice)}")
        return v


# --- ActiveRig / Config --------------------------------------------------


class ActiveRigSpec(Model):
    rig: Name


class Display(str, Enum):
    auto = "auto"
    always = "always"
    never = "never"


# --- PluginHost ------------------------------------------------------------

DRIVERS = ("jalv", "carla", "mod-host")
BUILTIN_HOST = "jalv"  # always exists; a stored PluginHost/jalv replaces it
APP_HOST = "app"  # the built-in runner for App plugins; not a PluginHost users write


class JalvHostSpec(Model):
    path: str | None = None  # jalv binary; default: patched build, $R7S_JALV, PATH


class CarlaHostSpec(Model):
    process: Literal["shared", "perPlugin"] = "perPlugin"  # perPlugin: a crash stops one plugin


class ModHostSpec(Model):
    pass


class PluginHostSpec(Model):
    driver: Literal["jalv", "carla", "mod-host", "app"]  # "app": internal, the App runner
    # Whether plugins asking for `ui: true` get a native window.
    display: Display = Display.auto
    jalv: JalvHostSpec | None = None
    carla: CarlaHostSpec | None = None
    mod_host: ModHostSpec | None = Field(default=None, alias="mod-host")

    @model_validator(mode="after")
    def _block_matches_driver(self) -> PluginHostSpec:
        for d in DRIVERS:
            if d != self.driver and getattr(self, d.replace("-", "_")) is not None:
                raise ValueError(f"'{d}' settings only apply to driver: {d}")
        return self

    @property
    def settings(self):
        """The driver's own block (defaults if not set)."""
        if self.driver == "app":
            return None
        block = getattr(self, self.driver.replace("-", "_"))
        if block is None:
            block = {"jalv": JalvHostSpec, "carla": CarlaHostSpec, "mod-host": ModHostSpec}[self.driver]()
        return block


class LogSpec(Model):
    backend: Literal["auto", "journal", "file"] = "auto"
    midi_cc: bool = Field(default=False, alias="midiCC")  # log every mapped CC value


class UiSpec(Model):
    enabled: bool = True
    # host:port. Localhost by default; set 0.0.0.0:7377 to expose the
    # read-only UI on the LAN on purpose.
    listen: str = "127.0.0.1:7377"

    @field_validator("listen")
    @classmethod
    def _listen(cls, v: str) -> str:
        host, sep, port = v.rpartition(":")
        if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("expected host:port, e.g. 127.0.0.1:7377 or 0.0.0.0:7377")
        return v


# Fields that left Config, and where they went.
MOVED_CONFIG_FIELDS = {
    "backend": "removed: use defaultHost to pick a PluginHost (the built-in one is 'jalv')",
    "display": "moved to PluginHost spec.display",
}


class ConfigSpec(Model):
    # PluginHost for plugins and rigs that don't set `host:`.
    default_host: Name | None = Field(default=None, alias="defaultHost")
    plugin_paths: list[str] | None = Field(default=None, alias="pluginPaths")
    # Deprecated: the built-in jalv host's path. Use PluginHost spec.jalv.path.
    jalv_path: str | None = Field(default=None, alias="jalvPath")
    log: LogSpec = Field(default_factory=LogSpec)
    ui: UiSpec = Field(default_factory=UiSpec)

    @model_validator(mode="before")
    @classmethod
    def _moved(cls, data: Any) -> Any:
        if isinstance(data, dict):
            moved = [f"'{k}' is {MOVED_CONFIG_FIELDS[k]}" for k in MOVED_CONFIG_FIELDS if k in data]
            if moved:
                raise ValueError("; ".join(moved))
        return data


# --- envelope ------------------------------------------------------------


class Metadata(Model):
    name: Name
    labels: dict[str, str] = Field(default_factory=dict)


class ConfigMetadata(Metadata):
    name: Name = "default"


class _Resource(Model):
    api_version: Literal["r7s/v1"] = Field(alias="apiVersion")


class Device(_Resource):
    kind: Literal["Device"]
    metadata: Metadata
    spec: DeviceSpec


class Rig(_Resource):
    kind: Literal["Rig"]
    metadata: Metadata
    spec: RigSpec


class ActiveRig(_Resource):
    kind: Literal["ActiveRig"]
    metadata: Metadata
    spec: ActiveRigSpec


class PluginHost(_Resource):
    kind: Literal["PluginHost"]
    metadata: Metadata
    spec: PluginHostSpec


# --- App -------------------------------------------------------------------

APP_TEMPLATES = ("midi", "state", "client", "id")


class AppAudio(Model):
    via: Literal["alsa"] = "alsa"  # the program plays through ALSA (PipeWire's ALSA plugin)
    outputs: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_]+$")]] = Field(min_length=1)


class AppMidi(Model):
    via: Literal["alsa"] = "alsa"  # the program reads the ALSA sequencer; r7s gives it {midi}


class AppPreset(MidiPreset):
    """A named sound for an App: MIDI sent after it starts, and/or flags."""

    args: list[str] = Field(default_factory=list)  # added to the end of the command

    EMPTY: ClassVar[str] = "a preset needs at least one of 'program', 'bank', 'cc', 'midi' or 'args'"

    @property
    def has_content(self) -> bool:
        return self.sends_midi or bool(self.args)


class AppSpec(Model):
    """A standalone program run as part of a rig (docs/DESIGN.md, App)."""

    command: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    audio: AppAudio
    midi: AppMidi | None = None
    stop_timeout: float = Field(5.0, alias="stopTimeout", ge=0, le=120)
    presets: dict[Name, AppPreset] = Field(default_factory=dict)
    preset_delay: float = Field(1.0, alias="presetDelay", ge=0, le=60)

    @model_validator(mode="after")
    def _midi_presets_need_midi(self) -> AppSpec:
        if self.midi is None:
            for name, p in self.presets.items():
                if p.sends_midi:
                    raise ValueError(f"preset {name!r} sends MIDI, so the App needs 'midi:' "
                                     "(r7s sends presets on the sequencer port {midi} names)")
        return self

    @field_validator("command")
    @classmethod
    def _templates(cls, v: list[str]) -> list[str]:
        for arg in v:
            for name in re.findall(r"\{([^{}]*)\}", arg):
                if name not in APP_TEMPLATES:
                    raise ValueError(f"unknown template {{{name}}}; use {', '.join('{' + t + '}' for t in APP_TEMPLATES)}")
        return v


class App(_Resource):
    kind: Literal["App"]
    metadata: Metadata
    spec: AppSpec


class Config(_Resource):
    kind: Literal["Config"]
    metadata: ConfigMetadata = Field(default_factory=ConfigMetadata)
    spec: ConfigSpec = Field(default_factory=ConfigSpec)


KINDS: dict[str, type[_Resource]] = {
    "Device": Device,
    "Rig": Rig,
    "ActiveRig": ActiveRig,
    "PluginHost": PluginHost,
    "App": App,
    "Config": Config,
}

Resource = Union[Device, Rig, ActiveRig, PluginHost, App, Config]
