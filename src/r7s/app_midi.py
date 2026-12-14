"""MIDI into apps over the ALSA sequencer (docs/DESIGN.md, App).

Programs find their MIDI inputs in one of two ways, and r7s handles both:

- **They subscribe to a source they're told about** (fm1-live's `--midi
  NAME`): r7sd owns one source port per app ("r7s-<id> midi") and passes
  its name as {midi}. Whatever reads from it is the program's input.
- **They open every source themselves** at startup (JUCE programs such as
  Helm), with input ports nobody else may subscribe to. r7s finds those by
  the program's pid (each sequencer client records its owner's).

Either way r7s then knows the program's input port. Presets are sent
straight to it. Rig MIDI connections are made with third-party
subscriptions where the port allows it; a source the program already
listens to itself counts as connected (linking it again would double every
note). Everything is re-checked every pass (hotplug, app restarts).
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from .apps import midi_port_name

log = logging.getLogger(__name__)
Address = tuple[int, int]


PRESET_PORT = "r7s presets"  # the port Device presets are sent from


class SeqPorts:
    """The sequencer operations AppMidi needs; tests replace it."""

    def __init__(self, name: str = "r7s apps"):
        from alsa_midi import SequencerClient  # noqa: PLC0415

        self._seq = SequencerClient(name)
        self._ports: dict[str, object] = {}

    def create(self, name: str) -> Address:
        from alsa_midi import PortCaps, PortType  # noqa: PLC0415

        port = self._seq.create_port(name, PortCaps.READ | PortCaps.SUBS_READ,
                                     PortType.MIDI_GENERIC | PortType.APPLICATION)
        self._ports[name] = port
        return (self._seq.client_id, port.port_id)

    def remove(self, name: str) -> None:
        port = self._ports.pop(name, None)
        if port is not None:
            port.close()

    def readers(self, addr: Address) -> list[Address]:
        """Ports subscribed to `addr` (whoever made the subscription)."""
        from alsa_midi import SubscriptionQueryType  # noqa: PLC0415

        return [(q.addr.client_id, q.addr.port_id)
                for q in self._seq.list_port_subscribers(addr, SubscriptionQueryType.READ)]

    def inputs_of(self, pid: int) -> list[Address]:
        """Writable ports of the sequencer clients process `pid` owns."""
        from alsa_midi import PortCaps, PortType  # noqa: PLC0415

        pids: dict[int, int | None] = {}
        out = []
        for p in self._seq.list_ports(type=PortType(0), only_connectable=False, include_no_export=True, sort=False):
            if not p.capability & PortCaps.WRITE:
                continue
            if p.client_id not in pids:
                try:
                    pids[p.client_id] = self._seq.get_client_info(p.client_id).pid
                except Exception:  # noqa: BLE001 - it went away
                    pids[p.client_id] = None
            if pids[p.client_id] == pid:
                out.append((p.client_id, p.port_id))
        return sorted(out)

    def send(self, name: str, dest: Address, messages: tuple[bytes, ...]) -> None:
        """Send from our port straight to `dest` (no subscription needed)."""
        from alsa_midi import MidiBytesEvent  # noqa: PLC0415

        port = self._ports[name]
        for msg in messages:
            self._seq.event_output(MidiBytesEvent(msg), port=port, dest=dest)
        self._seq.drain_output()

    def link(self, src: Address, dst: Address) -> None:
        self._seq.subscribe_port(src, dst)

    def unlink(self, src: Address, dst: Address) -> None:
        self._seq.unsubscribe_port(src, dst)

    def close(self) -> None:
        self._seq.close()


class AppMidi:
    def __init__(self, open_ports: Callable[[], SeqPorts] = SeqPorts):
        self._open = open_ports
        self._ports: SeqPorts | None = None
        self.error: str | None = None
        self._mine: dict[str, Address] = {}  # app plugin id -> r7s's port for it
        self._links: dict[str, set[tuple[Address, Address]]] = {}  # links r7s made, per app
        self._input_since: dict[str, tuple[Address, float]] = {}  # app id -> (its input, first seen)
        self._preset_port: Address | None = None  # r7s's port for Device presets
        self._preset_links: set[Address] = set()  # device inputs it's subscribed to

    def _seq(self) -> SeqPorts | None:
        if self._ports is None:
            try:
                self._ports = self._open()
                self.error = None
            except Exception as e:  # noqa: BLE001 - no sequencer: report it, retry later
                self.error = f"ALSA sequencer unavailable: {e}"
                return None
        return self._ports

    def ensure_port(self, plugin_id: str) -> str | None:
        """Make r7s's port for an app before the program starts. Returns why
        it couldn't, or None."""
        seq = self._seq()
        if seq is None:
            return self.error
        if plugin_id not in self._mine:
            try:
                self._mine[plugin_id] = seq.create(midi_port_name(plugin_id))
            except Exception as e:  # noqa: BLE001
                return f"can't create the sequencer port for {plugin_id}: {e}"
        return None

    def app_inputs(self, plugin_id: str, pid: int | None) -> list[Address]:
        """The program's input ports, the one to use first: what subscribed
        to r7s's port, else the ports its own sequencer clients have."""
        seq, mine = self._seq(), self._mine.get(plugin_id)
        if seq is None:
            return []
        readers = seq.readers(mine) if mine is not None else []
        own = seq.inputs_of(pid) if pid else []
        return readers + [a for a in own if a not in readers]

    def input_since(self, plugin_id: str, pid: int | None, now: float) -> float | None:
        """When the program's current input port was first seen (a restart
        makes a new one), or None if it has none open."""
        inputs = self.app_inputs(plugin_id, pid)
        if not inputs:
            self._input_since.pop(plugin_id, None)
            return None
        seen = self._input_since.get(plugin_id)
        if seen is None or seen[0] != inputs[0]:
            self._input_since[plugin_id] = seen = (inputs[0], now)
        return seen[1]

    def send(self, plugin_id: str, pid: int | None, messages: tuple[bytes, ...]) -> str | None:
        """Send MIDI straight to the app's input. Returns why it failed, or None."""
        seq = self._seq()
        if seq is None:
            return self.error
        if plugin_id not in self._mine:
            return f"no sequencer port for {plugin_id}"
        inputs = self.app_inputs(plugin_id, pid)
        if not inputs:
            return "the app has no MIDI input open"
        try:
            seq.send(midi_port_name(plugin_id), inputs[0], messages)
        except Exception as e:  # noqa: BLE001
            return f"can't send to {plugin_id}: {e}"
        return None

    def send_to(self, dest: Address, messages: tuple[bytes, ...]) -> str | None:
        """Send MIDI from r7s's preset port straight to any input, such as a
        hardware synth's (Device presets). Returns why it failed, or None."""
        seq = self._seq()
        if seq is None:
            return self.error
        if self._preset_port is None:
            try:
                self._preset_port = seq.create(PRESET_PORT)
            except Exception as e:  # noqa: BLE001
                return f"can't create the sequencer port for presets: {e}"
        if dest not in self._preset_links:
            # A hardware port (a kernel client) only opens its device while
            # something subscribes to it; without that, a direct event fails
            # with "No such device". The link stays: events are still sent to
            # `dest` only, and replugging makes a new address.
            try:
                seq.link(self._preset_port, dest)
                self._preset_links.add(dest)
            except Exception:  # noqa: BLE001 - a program's own port takes direct events anyway
                pass
        try:
            seq.send(PRESET_PORT, dest, messages)
        except Exception as e:  # noqa: BLE001 - e.g. the device went away
            return f"can't send to {dest[0]}:{dest[1]}: {e}"
        return None

    def sync(self, plugin_id: str, pid: int | None, sources: list[Address]) -> tuple[set[Address], str | None]:
        """Connect `sources` into the app; drop links r7s made that aren't
        wanted. Returns (sources the app hears now, why others aren't)."""
        seq = self._seq()
        if seq is None:
            return set(), self.error
        inputs = self.app_inputs(plugin_id, pid)
        made = self._links.setdefault(plugin_id, set())
        if not inputs:
            made.clear()  # the program's ports went with it
            return set(), "waiting for the app to open its MIDI input"
        dst = inputs[0]
        for src, old_dst in list(made):
            if old_dst != dst or src not in sources:
                if old_dst in inputs:
                    try:
                        seq.unlink(src, old_dst)
                    except Exception as e:  # noqa: BLE001
                        log.debug("unlink %s -> %s: %s", src, old_dst, e)
                made.discard((src, old_dst))
        connected, problem = set(), None
        for src in sources:
            if set(seq.readers(src)) & set(inputs):
                connected.add(src)  # r7s's link, or the program listens to it itself
                continue
            try:
                seq.link(src, dst)
            except Exception as e:  # noqa: BLE001
                problem = (f"can't connect {src[0]}:{src[1]} into the app ({e}); it picks its own MIDI "
                           "inputs, so restart it once the device is plugged in")
                continue
            made.add((src, dst))
            connected.add(src)
        return connected, problem

    def drop(self, plugin_id: str) -> None:
        """The app left the rig: remove r7s's port and links."""
        seq = self._ports
        for src, dst in self._links.pop(plugin_id, set()):
            try:
                if seq is not None:
                    seq.unlink(src, dst)
            except Exception:  # noqa: BLE001,S110 - already gone with the program
                pass
        if plugin_id in self._mine and seq is not None:
            seq.remove(midi_port_name(plugin_id))
        self._mine.pop(plugin_id, None)
        self._input_since.pop(plugin_id, None)

    def close(self) -> None:
        for pid in list(self._mine):
            self.drop(pid)
        if self._ports is not None:
            self._ports.close()
            self._ports = None
        self._preset_port = None
        self._preset_links.clear()
