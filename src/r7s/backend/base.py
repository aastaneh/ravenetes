"""Driver interface (the r7s equivalent of the CRI): a backend runs plugin
instances as JACK clients for one PluginHost."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

CLIENT_PREFIX = "r7s-"


def client_name(plugin_id: str) -> str:
    return f"{CLIENT_PREFIX}{plugin_id}"


@dataclass(frozen=True)
class InstanceSpec:
    """What a running instance is. A change to any field means a restart."""

    id: str
    uri: str  # LV2 URI, or a VST3 bundle's path
    host: str = "jalv"  # PluginHost name: moving a plugin to another host restarts it
    bundle: str | None = None
    ui: bool = False
    # Preset to restore. A file-backed preset is loaded at launch (jalv reads
    # the file fully); a #fragment preset is applied over stdin after launch.
    preset_path: str | None = None
    preset_uri: str | None = None
    # Hosts that load presets by name (Carla lists LV2 presets as programs).
    preset_label: str | None = None
    format: str = "lv2"  # "lv2" | "vst3" | "app"
    platform: str = "native"  # VST3 on Carla: "win64"/"win32" run through Carla's Wine bridge
    # Apps (format "app"): the program, as written in the App (templates unexpanded).
    command: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    stop_timeout: float = 5.0
    midi: bool = False  # r7s makes a sequencer port for it ({midi})

    @property
    def client(self) -> str:
        return client_name(self.id)


class BackendError(Exception):
    pass


class Instance(Protocol):
    spec: InstanceSpec

    @property
    def pid(self) -> int | None: ...
    def alive(self) -> bool: ...
    def exit_code(self) -> int | None: ...
    def set_param(self, symbol: str, value: float) -> None: ...
    def stop(self, timeout: float = 2.0) -> None: ...
    def output_tail(self, n: int = 20) -> list[str]: ...


class Backend(Protocol):
    name: str

    def start(self, spec: InstanceSpec, params: dict[str, float]) -> Instance: ...
    def problems(self) -> list[str]: ...  # environment issues, for status/system-check
    def info(self) -> dict: ...
