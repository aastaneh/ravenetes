"""Play 8 bars of acid house into the acid-house rig, and optionally record the mix.

    pw-jack uv run python examples/acid-house/play.py [--midi /dev/snd/midiC1D0] [out.wav]

The notes go out through a raw MIDI device (the VirMIDI cable the rig listens
to), like a hardware sequencer's would. With a WAV path, the player also
records what the rig sends to the speakers: a stereo JACK input connected to
the same plugin outputs, summed by JACK. 16-bit, scaled down only if it would
clip.
"""

from __future__ import annotations

import argparse
import array
import math
import os
import re
import threading
import time
import wave
from pathlib import Path

import jack

BPM, BARS = 124, 8
STEP = 60 / BPM / 4  # a 16th note
A = 45  # A1

# 16-step 303 lines: (note or None for a rest, accent, slide into the next note)
LINE1 = [(A, 1, 0), (A, 0, 0), (A + 12, 0, 1), (A, 0, 0), (None, 0, 0), (A + 3, 1, 0), (A, 0, 1), (A + 15, 0, 0),
         (A, 0, 0), (A + 12, 1, 0), (None, 0, 0), (A + 10, 0, 1), (A + 12, 0, 0), (A, 1, 0), (A + 7, 0, 1), (A + 5, 0, 0)]
LINE2 = [(A - 12, 1, 0), (None, 0, 0), (A - 12, 0, 0), (A - 9, 0, 1), (A - 7, 0, 0), (None, 0, 0), (A - 12, 1, 0),
         (None, 0, 0), (A - 12, 0, 1), (A, 0, 0), (None, 0, 0), (A - 2, 1, 0), (None, 0, 0), (A - 12, 0, 0),
         (A - 5, 1, 1), (A - 4, 0, 0)]

# What the rig sends to the speakers, as Carla names the ports in JACK.
MIX = {"L": ["r7s-drums:output_1", "r7s-acid1:Audio Output 1", "r7s-verb:output_1", "r7s-dist:Left Out"],
       "R": ["r7s-drums:output_2", "r7s-acid1:Audio Output 1", "r7s-verb:output_2", "r7s-dist:Right Out"]}


def song() -> list[tuple[float, bytes]]:
    """(seconds, MIDI message) for the whole piece, in time order."""
    events: list[tuple[float, bytes]] = []

    def at(step: float, *msg: int) -> None:
        events.append((step * STEP, bytes(msg)))

    for bar in range(BARS):
        b = bar * 16
        for s in range(16):
            t = b + s
            if s % 4 == 0:
                at(t, 0x99, 36, 120), at(t + 1, 0x89, 36, 0)  # kick on the beat
            if s in (4, 12):
                at(t, 0x99, 39, 110), at(t + 1, 0x89, 39, 0)  # clap on 2 and 4
            if s % 4 == 2:
                at(t, 0x99, 46, 90), at(t + 1, 0x89, 46, 0)  # open hat off the beat
            if bar >= 4 and s % 4 != 2:
                at(t, 0x99, 42, 127 if s % 2 else 100), at(t + 0.5, 0x89, 42, 0)  # 16th hats from bar 5
        for ch, line, first_bar in ((0, LINE1, 0), (1, LINE2, 2)):
            if bar < first_bar:
                continue
            for s, (note, accent, slide) in enumerate(line):
                if note is not None:
                    # a slide holds the note into the next one: Nekobi glides on the overlap
                    at(b + s, 0x90 | ch, note, 120 if accent else 80)
                    at(b + s + (1.1 if slide else 0.5), 0x80 | ch, note, 0)
        for s in range(0, 16, 2):  # filter sweeps (CC 74): channel 1 over 8 bars, channel 2 from bar 3
            x = (b + s) / (BARS * 16)
            at(b + s, 0xB0, 74, int(25 + 70 * x))
            if bar >= 2:
                at(b + s, 0xB1, 74, int(15 + 45 * x))
    end = BARS * 16 * STEP
    events += [(end + 0.01, bytes([0xB0 | ch, 123, 0])) for ch in (0, 1)]  # all notes off
    return sorted(events, key=lambda e: e[0])


def virmidi() -> str:
    """The first VirMIDI card's raw MIDI device."""
    cards = Path("/proc/asound/cards").read_text()
    m = re.search(r"^\s*(\d+) \[VirMIDI", cards, re.M)
    if not m:
        raise SystemExit("no VirMIDI card: sudo modprobe snd-virmidi, or pass --midi")
    return f"/dev/snd/midiC{m.group(1)}D0"


def write_wav(path: str, taken: dict[str, list[bytes]], rate: int) -> None:
    chans = [array.array("f", b"".join(taken[ch])) for ch in ("L", "R")]
    peak = max(max(map(abs, x), default=0.0) for x in chans) or 1e-9
    gain = 0.89 / peak if peak > 0.89 else 1.0  # -1 dBFS ceiling
    out = array.array("h", bytes(4 * len(chans[0])))
    for i, (left, right) in enumerate(zip(*chans)):
        out[2 * i] = int(max(-1.0, min(1.0, left * gain)) * 32767)
        out[2 * i + 1] = int(max(-1.0, min(1.0, right * gain)) * 32767)
    with wave.open(path, "wb") as w:
        w.setnchannels(2), w.setsampwidth(2), w.setframerate(rate), w.writeframes(out.tobytes())
    print(f"wrote {path}: {len(chans[0]) / rate:.1f} s, {rate} Hz, peak {20 * math.log10(peak):.1f} dBFS"
          + (f", scaled {20 * math.log10(gain):.1f} dB to avoid clipping" if gain < 1 else ""))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("wav", nargs="?", help="record the mix to this WAV file")
    ap.add_argument("--midi", help="raw MIDI device the rig listens to (default: the VirMIDI card)")
    args = ap.parse_args()
    events = song()

    client = jack.Client("r7s-acid-player")
    rec = {ch: client.inports.register(f"rec_{ch}") for ch in MIX}
    taken: dict[str, list[bytes]] = {"L": [], "R": []}
    recording = threading.Event()

    @client.set_process_callback
    def process(frames: int) -> None:
        if recording.is_set():
            for ch, port in rec.items():
                taken[ch].append(bytes(port.get_buffer()))

    with client:
        if args.wav:
            for ch, sources in MIX.items():
                for src in sources:
                    client.connect(src, rec[ch])
            recording.set()
        fd = os.open(args.midi or virmidi(), os.O_WRONLY)
        try:
            t0, i = time.perf_counter() + 0.2, 0
            while i < len(events):
                now = time.perf_counter() - t0
                if events[i][0] <= now:
                    os.write(fd, events[i][1])
                    i += 1
                else:
                    time.sleep(min(0.001, events[i][0] - now))
        finally:
            for ch in range(16):
                os.write(fd, bytes([0xB0 | ch, 123, 0]))
            os.close(fd)
        if args.wav:
            time.sleep(2.5)  # the reverb tail
            recording.clear()
            write_wav(args.wav, taken, client.samplerate)


if __name__ == "__main__":
    main()
