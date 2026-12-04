"""VST3 presets (.vstpreset): reading, writing, finding, and Carla's form.

Standard library only: the Carla helper imports this (it may run under a
Python that can't see r7s's dependencies).

A .vstpreset (VST3 SDK, PresetFile) is:
    header   'VST3' | version int32 (1) | class ID, 32 ASCII hex | list offset int64
    data     the chunks' bytes
    list     'List' | count int32 | count x (id 4 bytes | offset int64 | size int64)
little-endian, offsets from the start of the file. Chunk ids: 'Comp' (the
component's state: what restores the sound), 'Cont' (the edit
controller's state, optional), 'Info' (metadata XML, optional; r7s ignores
it).

Carla 2.5 hosts VST3 through JUCE, whose state blob is JUCE's
copyXmlToBinary: 'VC2!' | uint32 size | XML (NUL-terminated), the XML being
<VST3PluginState><IComponent>…</IComponent><IEditController>…</…>
with each block in JUCE's MemoryBlock base64 ("<size>.<chars>").
"""

from __future__ import annotations

import base64
import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path

HEADER = struct.Struct("<4si32sq")  # 'VST3', version, class ID, chunk list offset
ENTRY = struct.Struct("<4sqq")
SUFFIX = ".vstpreset"


class PresetError(Exception):
    pass


@dataclass(frozen=True)
class VstPreset:
    class_id: str  # 32 uppercase hex characters
    component: bytes
    controller: bytes | None = None


# --- the file format ----------------------------------------------------------

def parse(data: bytes) -> VstPreset:
    if len(data) < HEADER.size or data[:4] != b"VST3":
        raise PresetError("not a .vstpreset file (no VST3 header)")
    _, _version, cid, list_at = HEADER.unpack_from(data)
    if not 0 < list_at <= len(data) - 8 or data[list_at:list_at + 4] != b"List":
        raise PresetError("damaged .vstpreset: no chunk list")
    (count,) = struct.unpack_from("<i", data, list_at + 4)
    chunks: dict[bytes, bytes] = {}
    for i in range(max(count, 0)):
        at = list_at + 8 + i * ENTRY.size
        if at + ENTRY.size > len(data):
            raise PresetError("damaged .vstpreset: chunk list is cut short")
        cid4, off, size = ENTRY.unpack_from(data, at)
        if off < 0 or size < 0 or off + size > len(data):
            raise PresetError(f"damaged .vstpreset: chunk {cid4!r} lies outside the file")
        chunks[cid4] = data[off:off + size]
    if b"Comp" not in chunks:
        raise PresetError("this .vstpreset has no component state ('Comp' chunk)")
    try:
        class_id = cid.decode("ascii").upper()
    except UnicodeDecodeError as e:
        raise PresetError("damaged .vstpreset: unreadable class ID") from e
    return VstPreset(class_id, chunks[b"Comp"], chunks.get(b"Cont") or None)


def build(preset: VstPreset) -> bytes:
    if not re.fullmatch(r"[0-9A-Fa-f]{32}", preset.class_id):
        raise PresetError(f"bad VST3 class ID {preset.class_id!r}")
    body = bytearray()
    entries = []
    for cid4, data in ((b"Comp", preset.component), (b"Cont", preset.controller)):
        if data:
            entries.append((cid4, HEADER.size + len(body), len(data)))
            body += data
    list_at = HEADER.size + len(body)
    out = bytearray(HEADER.pack(b"VST3", 1, preset.class_id.upper().encode("ascii"), list_at))
    out += body + b"List" + struct.pack("<i", len(entries))
    for e in entries:
        out += ENTRY.pack(*e)
    return bytes(out)


def read(path: str | os.PathLike) -> VstPreset:
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        raise PresetError(f"can't read {path}: {e.strerror or e}") from e
    return parse(data)


def write(path: str | os.PathLike, preset: VstPreset) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_bytes(build(preset))
    os.replace(tmp, p)


# --- Carla's (JUCE's) form ----------------------------------------------------

_JUCE = ".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+"
_JUCE_INDEX = {c: i for i, c in enumerate(_JUCE)}


def juce_b64encode(data: bytes) -> str:
    """JUCE's MemoryBlock::toBase64Encoding: the bytes as one little-endian
    bit stream, 6 bits per character, after "<size>."."""
    out, acc, n = [], 0, 0
    for b in data:
        acc |= b << n
        n += 8
        while n >= 6:
            out.append(_JUCE[acc & 63])
            acc >>= 6
            n -= 6
    if n:
        out.append(_JUCE[acc & 63])
    return f"{len(data)}." + "".join(out)


def juce_b64decode(text: str) -> bytes:
    size_s, sep, body = text.strip().partition(".")
    if not sep or not size_s.isdigit():
        raise PresetError("bad state block in Carla's state")
    size = int(size_s)
    out, acc, n = bytearray(), 0, 0
    for ch in body:
        v = _JUCE_INDEX.get(ch)
        if v is None:
            raise PresetError("bad character in Carla's state")
        acc |= v << n
        n += 6
        while n >= 8 and len(out) < size:
            out.append(acc & 255)
            acc >>= 8
            n -= 8
    if len(out) != size:
        raise PresetError("Carla's state is cut short")
    return bytes(out)


def to_carla(preset: VstPreset) -> str:
    """The base64 chunk Carla's set_chunk_data takes for a VST3."""
    parts = f"<IComponent>{juce_b64encode(preset.component)}</IComponent>"
    if preset.controller:
        parts += f"<IEditController>{juce_b64encode(preset.controller)}</IEditController>"
    xml = f'<?xml version="1.0" encoding="UTF-8"?>\n\n<VST3PluginState>{parts}</VST3PluginState>'.encode() + b"\0"
    return base64.b64encode(b"VC2!" + struct.pack("<I", len(xml)) + xml).decode("ascii")


def from_carla(chunk_b64: str, class_id: str) -> VstPreset:
    """A preset from Carla's get_chunk_data for a VST3."""
    try:
        raw = base64.b64decode(chunk_b64, validate=True)
    except ValueError as e:
        raise PresetError("Carla's state isn't base64") from e
    if raw[:4] != b"VC2!" or len(raw) < 8:
        raise PresetError("Carla's state isn't in the form r7s knows (no VC2! header)")
    (size,) = struct.unpack_from("<I", raw, 4)
    xml = raw[8:8 + size].rstrip(b"\0").decode("utf-8", "replace")
    blocks = dict(re.findall(r"<(IComponent|IEditController)>([^<]*)</", xml))
    if "IComponent" not in blocks:
        raise PresetError("Carla's state has no component state")
    controller = juce_b64decode(blocks["IEditController"]) if blocks.get("IEditController") else None
    return VstPreset(class_id, juce_b64decode(blocks["IComponent"]), controller)


# --- where presets live -------------------------------------------------------

def preset_roots() -> list[Path]:
    """The VST3 SDK's preset locations on Linux, the user's first."""
    return [Path(os.path.expanduser("~/.vst3/presets")), Path("/usr/local/share/vst3/presets"),
            Path("/usr/share/vst3/presets")]


def _safe(part: str) -> str:
    return re.sub(r"[/\0]", "_", part).strip() or "_"


def plugin_dir(root: Path, vendor: str | None, plugin: str) -> Path:
    """<root>/<Vendor>/<Plugin>, as other VST3 hosts save them."""
    return root / _safe(vendor or "Unknown") / _safe(plugin)


def user_preset_path(vendor: str | None, plugin: str, name: str) -> Path:
    if not name.strip() or "/" in name or name in (".", ".."):
        raise PresetError(f"bad preset name {name!r}")
    return plugin_dir(preset_roots()[0], vendor, plugin) / f"{name}{SUFFIX}"


def is_path(ref: str) -> bool:
    return "/" in ref or ref.startswith("~") or ref.endswith(SUFFIX)


def available(vendor: str | None, plugin: str) -> dict[str, Path]:
    """Preset name -> file, earlier roots winning."""
    out: dict[str, Path] = {}
    for root in preset_roots():
        d = plugin_dir(root, vendor, plugin)
        try:
            files = sorted(d.rglob(f"*{SUFFIX}"))
        except OSError:
            continue
        for f in files:
            out.setdefault(f.relative_to(d).as_posix()[: -len(SUFFIX)], f)
    return out


def find(ref: str, vendor: str | None, plugin: str) -> tuple[Path | None, str | None]:
    """A rig's `preset:` for a VST3 -> (file, None) or (None, why): a name in
    the plugin's preset folders, or an absolute/~ path to a .vstpreset."""
    if is_path(ref):
        p = Path(os.path.expanduser(ref))
        if not p.is_absolute():
            return None, f"preset path {ref!r} must be absolute (or start with ~), or just a preset name"
        return (p, None) if p.is_file() else (None, f"preset file {ref!r} not found")
    have = available(vendor, plugin)
    if ref in have:
        return have[ref], None
    folded = {k.casefold(): v for k, v in have.items()}
    if ref.casefold() in folded:
        return folded[ref.casefold()], None
    where = plugin_dir(preset_roots()[0], vendor, plugin)
    if not have:
        return None, f"no presets for {plugin} (save one with `r7sctl preset save`; they go in {where})"
    import difflib  # noqa: PLC0415

    close = difflib.get_close_matches(ref, list(have), n=1, cutoff=0.6)
    hint = f"; did you mean {close[0]!r}?" if close else "; available: " + ", ".join(list(have)[:10])
    return None, f"no preset {ref!r} for {plugin}{hint}"
