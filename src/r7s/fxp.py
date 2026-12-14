"""VST2 presets (.fxp, .fxb): reading, writing, finding, and Carla's forms.

Standard library only: the Carla helper imports this (it may run under a
Python that can't see r7s's dependencies).

Steinberg's fxprogram/fxbank files, big-endian:
    'CcnK' | byteSize int32 | kind | version int32 | fxID (4 bytes) | fxVersion int32
then by kind:
    'FxCk'  a program of values:  numParams int32 | name[28] | numParams x float32
    'FPCh'  a program chunk:      numParams int32 | name[28] | size int32 | bytes
    'FxBk'  a bank of 'FxCk's:    numPrograms int32 | future[128] | programs
    'FBCh'  a bank chunk:         numPrograms int32 | future[128] | size int32 | bytes
A version 2 bank's `future` starts with the current program (int32).
r7s goes by the kind inside a file, not its suffix (.fxp: program, .fxb: bank).

How Carla 2.5 takes them (see docs/DESIGN.md, "VST2 presets"): through the
Wine bridge, Carla's chunk is a whole bank file and only banks load; native,
it's the plugin's raw chunk. `to_carla` and `from_carla` do the adapting.
"""

from __future__ import annotations

import base64
import os
import struct
from dataclasses import dataclass, field, replace
from pathlib import Path

HEAD = struct.Struct(">4si4si4si")  # 'CcnK', byteSize, kind, version, fxID, fxVersion
KINDS = ("FxCk", "FPCh", "FxBk", "FBCh")
SUFFIXES = (".fxp", ".fxb")
NAME = 28  # bytes in a program name
FUTURE = 128  # bytes reserved in a bank header


class PresetError(Exception):
    pass


@dataclass(frozen=True)
class Program:
    name: str
    params: tuple[float, ...]


@dataclass(frozen=True)
class FxPreset:
    kind: str  # one of KINDS
    fx_id: int  # the plugin's VST2 unique ID
    fx_version: int = 1  # the plugin's version
    name: str = ""  # FxCk, FPCh
    params: tuple[float, ...] = ()  # FxCk
    chunk: bytes | None = None  # FPCh, FBCh
    programs: tuple[Program, ...] = field(default_factory=tuple)  # FxBk
    num_programs: int = 1  # FBCh
    current: int = 0  # banks, version 2

    @property
    def is_bank(self) -> bool:
        return self.kind in ("FxBk", "FBCh")

    @property
    def suffix(self) -> str:
        return ".fxb" if self.is_bank else ".fxp"


def id_text(fx_id: int) -> str:
    """'AnDl' for 0x416E446C; hex when it isn't printable."""
    b = fx_id.to_bytes(4, "big", signed=fx_id < 0)
    return b.decode("ascii") if all(32 <= c < 127 for c in b) else f"0x{fx_id & 0xFFFFFFFF:08X}"


def _name(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("latin-1").strip()


def _int(data: bytes, at: int, what: str) -> int:
    if at + 4 > len(data):
        raise PresetError(f"damaged preset: cut short before its {what}")
    return struct.unpack_from(">i", data, at)[0]


def _floats(data: bytes, at: int, n: int) -> tuple[float, ...]:
    if n < 0 or at + 4 * n > len(data):
        raise PresetError("damaged preset: its parameter values are cut short")
    return struct.unpack_from(f">{n}f", data, at)


def _chunk(data: bytes, at: int) -> bytes:
    size = _int(data, at, "chunk size")
    if size < 0 or at + 4 + size > len(data):
        raise PresetError("damaged preset: its chunk is cut short")
    return data[at + 4:at + 4 + size]


def parse(data: bytes) -> FxPreset:
    if len(data) < HEAD.size + 4 or data[:4] != b"CcnK":
        raise PresetError("not an .fxp/.fxb preset (no CcnK header)")
    _, _size, kind_b, version, fx_id_b, fx_version = HEAD.unpack_from(data)
    kind = kind_b.decode("latin-1")
    if kind not in KINDS:
        raise PresetError(f"unknown preset kind {kind!r} (r7s reads {', '.join(KINDS)})")
    fx_id = int.from_bytes(fx_id_b, "big")
    count = _int(data, 24, "count")
    base = {"kind": kind, "fx_id": fx_id, "fx_version": fx_version}
    if kind in ("FxCk", "FPCh"):
        name = _name(data[28:28 + NAME])
        if kind == "FxCk":
            return FxPreset(**base, name=name, params=_floats(data, 28 + NAME, count))
        return FxPreset(**base, name=name, chunk=_chunk(data, 28 + NAME))
    current = _int(data, 28, "current program") if version >= 2 else 0
    at = 28 + FUTURE
    if kind == "FBCh":
        return FxPreset(**base, chunk=_chunk(data, at), num_programs=count, current=current)
    programs = []
    for i in range(max(count, 0)):
        sub = parse_program(data[at:], i)
        programs.append(Program(sub.name, sub.params))
        at += HEAD.size + 4 + NAME + 4 * len(sub.params)
    return FxPreset(**base, programs=tuple(programs), num_programs=count, current=current)


def parse_program(data: bytes, i: int) -> FxPreset:
    try:
        p = parse(data)
    except PresetError as e:
        raise PresetError(f"damaged bank: program {i + 1}: {e}") from e
    if p.kind != "FxCk":
        raise PresetError(f"damaged bank: program {i + 1} is {p.kind}, not FxCk")
    return p


def _head(kind: str, body: bytes, p: FxPreset, version: int = 1) -> bytes:
    rest = struct.pack(">4si", kind.encode(), version) + (p.fx_id & 0xFFFFFFFF).to_bytes(4, "big")
    rest += struct.pack(">i", p.fx_version) + body
    return b"CcnK" + struct.pack(">i", len(rest)) + rest


def _pname(name: str) -> bytes:
    return name.encode("latin-1", "replace")[:NAME - 1].ljust(NAME, b"\0")


def build(p: FxPreset, version: int | None = None) -> bytes:
    """The file. A bank is version 1, or 2 when its current program isn't
    the first (only version 2 records it; JUCE, and so Carla's Wine bridge,
    refuses anything newer than 1)."""
    bank_version = version or (2 if p.current else 1)
    if p.kind == "FxCk":
        body = struct.pack(">i", len(p.params)) + _pname(p.name) + struct.pack(f">{len(p.params)}f", *p.params)
    elif p.kind == "FPCh":
        chunk = p.chunk or b""
        body = struct.pack(">i", 0) + _pname(p.name) + struct.pack(">i", len(chunk)) + chunk
    elif p.kind == "FBCh":
        chunk = p.chunk or b""
        future = struct.pack(">i", p.current).ljust(FUTURE, b"\0")
        return _head("FBCh", struct.pack(">i", p.num_programs) + future + struct.pack(">i", len(chunk)) + chunk, p,
                     bank_version)
    elif p.kind == "FxBk":
        future = struct.pack(">i", p.current).ljust(FUTURE, b"\0")
        progs = b"".join(build(FxPreset("FxCk", p.fx_id, p.fx_version, q.name, q.params)) for q in p.programs)
        return _head("FxBk", struct.pack(">i", len(p.programs)) + future + progs, p, bank_version)
    else:
        raise PresetError(f"unknown preset kind {p.kind!r}")
    return _head(p.kind, body, p)


def read(path: str | os.PathLike) -> FxPreset:
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise PresetError(f"can't read {path}: {e.strerror or e}") from e
    return parse(data)


def write_bytes(path: str | os.PathLike, data: bytes) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)


# --- Carla's forms -------------------------------------------------------------

def to_carla(p: FxPreset, platform: str) -> dict:
    """What the Carla helper does to load a preset: {"chunk": base64} for
    set_chunk_data, or {"params": [values by index]} to set one by one;
    "program": the program to select after a bank's chunk (the bridge keeps
    the plugin's current one)."""
    bridged = platform != "native"
    if p.kind == "FxCk":
        return {"params": list(p.params)}
    if p.kind == "FxBk":
        if bridged:  # the bridge loads every program of a bank (version 1 only)
            return {"chunk": base64.b64encode(build(p, version=1)).decode("ascii"),
                    "program": p.current if 0 <= p.current < len(p.programs) else 0}
        if not p.programs:
            raise PresetError("the bank has no programs")
        prog = p.programs[p.current if 0 <= p.current < len(p.programs) else 0]
        return {"params": list(prog.params)}
    if bridged:  # the bridge loads bank files only (version 1): a program chunk becomes a one-program bank
        bank = FxPreset("FBCh", p.fx_id, p.fx_version, chunk=p.chunk) if p.kind == "FPCh" else p
        return {"chunk": base64.b64encode(build(bank, version=1)).decode("ascii")}
    return {"chunk": base64.b64encode(p.chunk or b"").decode("ascii")}


def splice_program(p: FxPreset, state: bytes, platform: str, num_programs: int, current: int) -> dict | None:
    """Load a program chunk into a plugin that keeps bank and program
    chunks apart. Carla only passes bank chunks, so a program chunk given as
    a bank breaks such a plugin (TAL-U-No-62 went silent). When the plugin's
    bank (`state`, Carla's chunk) is exactly `num_programs` chunks the size
    of this one, the program is written into the current program's slot and
    the whole bank is sent: {"chunk": base64}. None when that doesn't fit."""
    if p.kind != "FPCh" or not p.chunk or num_programs < 2 or not 0 <= current < num_programs:
        return None
    bridged = platform != "native"
    try:
        bank = parse(state) if bridged else None
    except PresetError:
        return None
    if bridged and bank.kind != "FBCh":
        return None
    chunk = bank.chunk if bridged else state
    size = len(p.chunk)
    if not chunk or len(chunk) != num_programs * size:
        return None
    new = chunk[:current * size] + p.chunk + chunk[(current + 1) * size:]
    out = build(replace(bank, chunk=new, current=0), version=1) if bridged else new
    return {"chunk": base64.b64encode(out).decode("ascii")}


def from_carla(state: dict, fx_id: int | None, platform: str) -> tuple[bytes, str]:
    """A preset file (bytes, suffix) from the helper's getState reply:
    {"chunk": base64 or None, "params": [values], "program": name,
    "programIndex": int}."""
    chunk = base64.b64decode(state["chunk"]) if state.get("chunk") else b""
    if platform != "native":
        if not chunk:
            raise PresetError("Carla's Wine bridge returned no state")
        p = parse(chunk)  # the bridge's chunk is a whole preset file
        current = state.get("programIndex")
        if p.kind == "FxBk" and isinstance(current, int) and 0 <= current < len(p.programs):
            return build(replace(p, current=current)), p.suffix  # version 2: it records the current program
        return chunk, p.suffix
    if fx_id is None:
        raise PresetError("r7s doesn't know this plugin's VST2 unique ID, which a preset file needs")
    if chunk:
        return build(FxPreset("FBCh", fx_id, chunk=chunk)), ".fxb"
    values = tuple(float(v) for v in state.get("params") or ())
    return build(FxPreset("FxCk", fx_id, name=state.get("program") or "", params=values)), ".fxp"


# --- where presets live --------------------------------------------------------

def preset_roots() -> list[Path]:
    """VST2 has no standard place; r7s uses the VST3 layout under ~/.vst."""
    return [Path(os.path.expanduser("~/.vst/presets")), Path("/usr/local/share/vst/presets"),
            Path("/usr/share/vst/presets")]


def plugin_dir(root: Path, vendor: str | None, plugin: str) -> Path:
    from .vstpreset import plugin_dir as vst3_dir  # noqa: PLC0415

    return vst3_dir(root, vendor, plugin)


def user_preset_path(vendor: str | None, plugin: str, name: str, suffix: str) -> Path:
    if not name.strip() or "/" in name or name in (".", ".."):
        raise PresetError(f"bad preset name {name!r}")
    return plugin_dir(preset_roots()[0], vendor, plugin) / f"{name}{suffix}"


def is_path(ref: str) -> bool:
    return "/" in ref or ref.startswith("~") or ref.lower().endswith(SUFFIXES)


def available(vendor: str | None, plugin: str) -> dict[str, Path]:
    """Preset name -> file, earlier roots winning."""
    out: dict[str, Path] = {}
    for root in preset_roots():
        d = plugin_dir(root, vendor, plugin)
        try:
            files = sorted(f for f in d.rglob("*") if f.suffix.lower() in SUFFIXES and f.is_file())
        except OSError:
            continue
        for f in files:
            out.setdefault(f.relative_to(d).as_posix()[: -len(f.suffix)], f)
    return out


def find(ref: str, vendor: str | None, plugin: str,
         programs: list[str] = ()) -> tuple[Path | None, str | None, str | None]:
    """A rig's `preset:` for a VST2 -> (file, None, None), (None, program,
    None) for one of the plugin's own programs, or (None, None, why)."""
    if is_path(ref):
        p = Path(os.path.expanduser(ref))
        if not p.is_absolute():
            return None, None, f"preset path {ref!r} must be absolute (or start with ~), or just a preset name"
        return (p, None, None) if p.is_file() else (None, None, f"preset file {ref!r} not found")
    have = available(vendor, plugin)
    if ref in have:
        return have[ref], None, None
    if ref in programs:
        return None, ref, None
    folded = {k.casefold(): v for k, v in have.items()}
    if ref.casefold() in folded:
        return folded[ref.casefold()], None, None
    by_fold = {q.casefold(): q for q in programs}
    if ref.casefold() in by_fold:
        return None, by_fold[ref.casefold()], None
    names = [*have, *(q for q in programs if q not in have)]
    where = plugin_dir(preset_roots()[0], vendor, plugin)
    if not names:
        return None, None, (f"no presets for {plugin} (save one with `r7sctl preset save`; "
                            f"they go in {where})")
    import difflib  # noqa: PLC0415

    close = difflib.get_close_matches(ref, names, n=1, cutoff=0.6)
    hint = f"; did you mean {close[0]!r}?" if close else "; available: " + ", ".join(names[:10])
    return None, None, f"no preset {ref!r} for {plugin}{hint}"
