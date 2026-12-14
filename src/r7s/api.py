"""r7sd API logic, independent of the HTTP transport.

Every method returns (http_status, json_payload).
"""

from __future__ import annotations

import copy
import difflib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path

import yaml

from . import __version__
from .diagnostics import Diagnostic
from .hw.inventory import Hardware
from .hw.pipewire import PipeWireError
from .loader import LoadResult, load_document
from .lv2.world import PluginWorld
from .reconciler import Reconciler
from .schema import KINDS
from .store import Store, _spec_key, merged
from .validate import validate_environment, validate_hardware, validate_structure

KIND_ALIASES = {
    "rig": "Rig", "rigs": "Rig",
    "device": "Device", "devices": "Device", "dev": "Device",
    "activerig": "ActiveRig", "activerigs": "ActiveRig",
    "pluginhost": "PluginHost", "pluginhosts": "PluginHost", "host": "PluginHost", "hosts": "PluginHost",
    "config": "Config", "configs": "Config",
    "app": "App", "apps": "App",
}


def canonical_kind(k: str) -> str | None:
    if k in KINDS:
        return k
    return KIND_ALIASES.get(k.lower())


def _diag_payload(ds: list[Diagnostic]) -> list[dict]:
    return [d.to_dict() for d in ds]


class Api:
    def __init__(
        self,
        store: Store,
        reconciler: Reconciler,
        make_world: Callable[[LoadResult], PluginWorld],
        hw_snapshot: Callable[[], Hardware],
        socket_path: str | None = None,
    ):
        self.store = store
        self.reconciler = reconciler
        self.make_world = make_world
        self.hw_snapshot = hw_snapshot
        self.socket_path = socket_path
        self.started = time.time()
        self.ui = None  # UiServer, set by the daemon

    # --- admission ---------------------------------------------------------

    def _parse(self, docs: list[dict]) -> LoadResult:
        incoming = LoadResult()
        for d in docs:
            lines = {tuple(p): int(line) for p, line in d.get("lines", [])}
            load_document(d.get("data"), d.get("source") or "<api>", Path("/"), lines, incoming)
        return incoming

    def _admit(self, incoming: LoadResult, deleting: set[tuple[str, str]] = frozenset()) -> list[Diagnostic]:
        base = self.store.as_load_result(exclude=set(deleting))
        combined = merged(base, incoming.resources)
        diags = validate_structure(combined, strict_refs=True)
        if incoming.resources:
            world = self.make_world(combined)
            diags += [d for d in validate_environment(incoming, world, combined) if d.severity != "info"]
            diags += self._hw_warnings(incoming, combined)
        return diags

    def _hw_warnings(self, incoming: LoadResult, combined: LoadResult) -> list[Diagnostic]:
        try:
            hw = self.hw_snapshot()
        except PipeWireError as e:
            return validate_hardware(incoming, combined, None, str(e))
        return validate_hardware(incoming, combined, hw)

    # --- endpoints -----------------------------------------------------------

    def apply(self, body: dict) -> tuple[int, dict]:
        incoming = self._parse(body.get("documents") or [])
        if not incoming.report.ok:
            return 422, {"diagnostics": _diag_payload(incoming.report.diagnostics)}
        if not incoming.resources:
            return 400, {"error": "no resources in request"}
        diags = self._admit(incoming)
        if any(d.severity == "error" for d in diags):
            n = sum(d.severity == "error" for d in diags)
            refs = ", ".join(r.ref for r in incoming.resources)
            self.reconciler.event("reconciler", "ApplyRejected", "r7sd", f"{n} error(s) in {refs}", errors=n)
            return 422, {"diagnostics": _diag_payload(diags)}
        results = []
        dry = bool(body.get("dryRun"))
        for r in incoming.resources:
            if dry:
                old = self.store.get(r.kind, r.name)
                action = "created" if old is None else (
                    "unchanged" if _spec_key(old.manifest) == _spec_key(r.raw) else "configured")
            else:
                stored, action = self.store.put(r.kind, r.name, r.raw, r.source)
                if action != "unchanged":
                    self.reconciler.event("reconciler", "Applied", f"{r.kind.lower()}/{r.name}",
                                          f"{action} (generation {stored.generation}) from {r.source}",
                                          generation=stored.generation, source=r.source)
            results.append({"ref": r.ref, "action": action})
        if not dry:
            self.reconciler.poke()
        return 200, {"results": results, "diagnostics": _diag_payload(diags), "dryRun": dry,
                     "revision": self.store.revision}

    def delete(self, refs: list[dict], dry: bool = False) -> tuple[int, dict]:
        keys = set()
        missing = []
        for ref in refs:
            kind = canonical_kind(ref.get("kind", ""))
            name = ref.get("name", "")
            if kind is None or self.store.get(kind, name) is None:
                missing.append(f"{ref.get('kind')}/{name}")
            else:
                keys.add((kind, name))
        if missing:
            return 404, {"error": "not found: " + ", ".join(missing)}
        diags = self._admit(LoadResult(), deleting=keys)
        errors = [d for d in diags if d.severity == "error"]
        if errors:
            return 422, {"diagnostics": _diag_payload(errors),
                         "error": "deleting would leave dangling references"}
        if not dry:
            for k in sorted(keys):
                self.store.delete(*k)
                self.reconciler.event("reconciler", "Deleted", f"{k[0].lower()}/{k[1]}", "deleted")
            self.reconciler.poke()
        return 200, {"results": [{"ref": f"{k}/{n}", "action": "deleted"} for k, n in sorted(keys)],
                     "dryRun": dry, "revision": self.store.revision}

    def _with_status(self, s) -> dict:
        d = s.to_dict()
        st = self.reconciler.status
        if s.kind == "Rig":
            d["status"] = st.get("rigs", {}).get(s.name)
        elif s.kind == "Device":
            d["status"] = st.get("devices", {}).get(s.name)
        elif s.kind == "PluginHost":
            d["status"] = st.get("hosts", {}).get(s.name)
        elif s.kind == "ActiveRig":
            d["status"] = {"activeRig": st.get("activeRig")}
        return d

    def list(self, kind: str | None) -> tuple[int, dict]:
        k = None
        if kind and kind.lower() != "all":
            k = canonical_kind(kind)
            if k is None:
                return 400, {"error": f"unknown kind {kind!r}"}
        return 200, {"items": [self._with_status(s) for s in self.store.list(k)]}

    def get(self, kind: str, name: str) -> tuple[int, dict]:
        k = canonical_kind(kind)
        if k is None:
            return 400, {"error": f"unknown kind {kind!r}"}
        s = self.store.get(k, name)
        if s is None:
            return 404, {"error": f"{k}/{name} not found"}
        d = self._with_status(s)
        objs = {f"{k.lower()}/{name}"}
        if k == "PluginHost":
            objs.add(f"host/{name}")  # the reconciler's own events about a host
        d["events"] = [
            e.to_dict() for e in self.reconciler.events
            if e.object in objs
            or (k == "Rig" and e.rig == name and e.type in ("plugin", "connection", "xrun", "midi"))
        ][-50:]
        return 200, d

    def status(self) -> tuple[int, dict]:
        st = dict(self.reconciler.status)
        st["starting"] = self.reconciler.reconciled_revision < 0  # no pass finished yet
        if self.ui is not None:
            st["ui"] = {"url": self.ui.url, "listen": self.ui.listen, "error": self.ui.error,
                        "clients": self.ui.broadcaster.clients}
        st["revision"] = self.store.revision
        st["reconciledRevision"] = self.reconciler.reconciled_revision
        sinks = self.reconciler.log.sinks
        st["daemon"] = {
            "version": __version__,
            "log": {"backend": self.reconciler.log.backend,
                    "file": str(sinks[0].path) if sinks and getattr(sinks[0], "name", "") == "file" else None},
            "pid": os.getpid(),
            "uptime": round(time.time() - self.started, 1),
            "socket": self.socket_path,
            "stateDir": str(self.store.dir.parent),
            "plugins": len(self.reconciler.world.plugins) if self.reconciler.world else None,
        }
        return 200, st

    def window(self, plugin: str, body: dict) -> tuple[int, dict]:
        """Open or close a plugin's window. Live only: nothing is stored."""
        if not isinstance(body.get("open"), bool):
            return 400, {"error": "body needs 'open': true or false"}
        source = str(body.get("source") or "the API")[:40]
        return self.reconciler.request_window(plugin, body["open"], source)

    def save_preset(self, plugin: str, body: dict) -> tuple[int, dict]:
        """Save a running VST3's state as a .vstpreset, or a VST2's as an
        .fxp/.fxb, by name in the plugin's preset folder (or at an absolute
        `path`)."""
        from . import vstpreset  # noqa: PLC0415

        name, path = body.get("name"), body.get("path")
        if not isinstance(name, str) or not name.strip():
            return 400, {"error": "body needs 'name': the preset's name"}
        code, st = self.reconciler.request_state(plugin)
        if code != 200:
            return code, st
        if st.get("format") == "vst2":
            return self._save_fx(plugin, name, path, body, st)
        if not st.get("classId"):
            if st.get("platform", "native") != "native":
                return 409, {"error": f"{st['name']} is a Windows plugin: saving its presets isn't supported yet "
                                      "(a .vstpreset needs the plugin's class ID, and r7s can't read it from a "
                                      "Windows plugin). Loading .vstpreset files works."}
            return 409, {"error": f"r7s couldn't read {st['name']}'s class ID, which a .vstpreset needs"}
        try:
            if path:
                target = Path(os.path.expanduser(path))
                if not target.is_absolute():
                    return 400, {"error": f"path {path!r} must be absolute"}
            else:
                target = vstpreset.user_preset_path(st.get("maker"), st["name"], name)
            if target.exists() and not body.get("overwrite"):
                return 409, {"error": f"{target} already exists; overwrite it with --force", "path": str(target)}
            preset = vstpreset.from_carla(st["chunk"], st["classId"])
            vstpreset.write(target, preset)
        except vstpreset.PresetError as e:
            return 500, {"error": str(e)}
        except OSError as e:
            return 500, {"error": f"can't write {target}: {e.strerror or e}"}
        ref = name if not path else str(target)
        self.reconciler.event("plugin", "PresetSaved", f"plugin/{plugin}", f"state saved to {target}")
        return 200, {"plugin": plugin, "path": str(target), "preset": ref, "bytes": len(preset.component)}

    def _save_fx(self, plugin: str, name: str, path: str | None, body: dict, st: dict) -> tuple[int, dict]:
        """Save a running VST2's state as an .fxb (a chunk) or .fxp (values)."""
        from . import fxp  # noqa: PLC0415

        try:
            data, suffix = fxp.from_carla(st, st.get("uniqueId"), st.get("platform") or "native")
            if path:
                target = Path(os.path.expanduser(path))
                if not target.is_absolute():
                    return 400, {"error": f"path {path!r} must be absolute"}
                if target.suffix.lower() not in fxp.SUFFIXES:
                    target = target.with_name(target.name + suffix)
            else:
                target = fxp.user_preset_path(st.get("maker"), st["name"], name, suffix)
            others = [target.with_suffix(x) for x in fxp.SUFFIXES if x != target.suffix.lower()] if not path else []
            clash = next((t for t in (target, *others) if t.exists()), None)
            if clash is not None and not body.get("overwrite"):
                return 409, {"error": f"{clash} already exists; overwrite it with --force", "path": str(clash)}
            fxp.write_bytes(target, data)
            for t in others:  # NAME.fxp replaced by NAME.fxb (or back): one preset per name
                if t.exists():
                    t.unlink()
        except fxp.PresetError as e:
            return 500, {"error": str(e)}
        except OSError as e:
            return 500, {"error": f"can't write {target}: {e.strerror or e}"}
        ref = name if not path else str(target)
        self.reconciler.event("plugin", "PresetSaved", f"plugin/{plugin}", f"state saved to {target}")
        return 200, {"plugin": plugin, "path": str(target), "preset": ref, "bytes": len(data)}

    def events(self, since: float = 0.0) -> tuple[int, dict]:
        return 200, {"events": [e.to_dict() for e in self.reconciler.events if e.time > since],
                     "backend": self.reconciler.log.backend}

    def diff(self, body: dict) -> tuple[int, dict]:
        incoming = self._parse(body.get("documents") or [])
        if not incoming.report.ok:
            return 422, {"diagnostics": _diag_payload(incoming.report.diagnostics)}
        out = []
        for r in incoming.resources:
            old = self.store.get(r.kind, r.name)
            new_text = yaml.safe_dump(r.raw, sort_keys=False)
            if old is None:
                state, old_text = "new", ""
            else:
                old_text = yaml.safe_dump(old.manifest, sort_keys=False)
                state = "unchanged" if _spec_key(old.manifest) == _spec_key(r.raw) else "changed"
            text = "".join(difflib.unified_diff(
                old_text.splitlines(True), new_text.splitlines(True),
                fromfile=f"live/{r.ref}", tofile=f"{r.source}/{r.ref}"))
            out.append({"ref": r.ref, "state": state, "diff": text if state != "unchanged" else ""})
        return 200, {"items": out}

    def snapshot(self, rig: str) -> tuple[int, dict]:
        """The Rig with parameter values as they are now on the running plugins."""
        s = self.store.get("Rig", rig)
        if s is None:
            return 404, {"error": f"Rig/{rig} not found"}
        if self.reconciler.status.get("activeRig") != rig:
            return 409, {"error": f"Rig/{rig} is not active; only the active rig has live values"}
        manifest = copy.deepcopy(s.manifest)
        changed = []
        desired = self.reconciler.desired
        for p in (manifest.get("spec") or {}).get("plugins") or []:
            live = self.reconciler.live_params(p.get("id"))
            want = desired.plugins.get(p.get("id")) if desired else None
            if live is None or want is None or want.plugin is None:
                continue
            params = p.setdefault("parameters", {}) or {}
            p["parameters"] = params
            defaults = {q.symbol: q.default for q in want.plugin.ports}
            for sym, val in sorted(live.items()):
                port = want.plugin.port(sym)
                in_spec = sym in params
                if not in_spec and defaults.get(sym) is not None and abs(defaults[sym] - val) < 1e-9:
                    continue
                if abs(want.params.get(sym, float("nan")) - val) < 1e-9 and in_spec:
                    continue
                shown = _shown_value(port, val)
                if isinstance(params.get(sym), dict):
                    params[sym]["value"] = shown
                else:
                    params[sym] = shown
                changed.append(f"{p['id']}.{sym}")
        return 200, {"manifest": manifest, "changed": changed,
                     "yaml": yaml.safe_dump(manifest, sort_keys=False)}


def _shown_value(port, val: float):
    if port is not None:
        if port.toggled:
            return val >= 0.5
        if port.scale_points:
            for sp in port.scale_points:
                if abs(sp.value - val) < 1e-6:
                    return sp.label
        if port.integer:
            return int(round(val))
    return float(f"{val:.6g}")


def dumps(payload) -> bytes:
    return json.dumps(payload, default=str).encode()

