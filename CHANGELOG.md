# Changelog

## 0.1.0 (2026-12-13)

The first release. r7s is active, experimental software: see the warning
at the top of the README before trusting it with a gig.

### Rigs in YAML
- `Device`, `Rig`, `ActiveRig`, `PluginHost` and `Config` resources,
  applied with `r7sctl apply` and kept running by the `r7sd` daemon.
- Two-tier validation (`r7sctl validate`, `--live` against the running
  daemon's hardware and plugins).
- Devices by USB/PCI ID or ALSA name, so a rig survives replugging and
  moving between USB ports.
- Crashed plugins restart with backoff; pulled cables and unplugged devices
  reconnect.

### Plugins
- LV2 on jalv (a patched build for live parameter changes) or Carla.
- VST3 and VST2 on Carla, Linux builds.
- Windows VST3 and VST2 plugins, 64- and 32-bit, through Carla's Wine bridge
  (experimental).
- Presets: LV2 presets, `.vstpreset` for VST3, `.fxp`/`.fxb` and built-in
  programs for VST2; `r7sctl preset save` writes them.
- Apps (experimental): standalone programs as rig members, with MIDI and
  audio wired like plugins.
- Carla hosts run each plugin in its own process by default, so one crash
  stops one plugin.

### MIDI
- MIDI controllers as Devices; knob-to-parameter mappings (`cc`, `channel`,
  `device`, `min`/`max`).
- `r7sctl midi devices` and `r7sctl midi listen` to find which knob sends
  what.

### Seeing what's going on
- A read-only web UI with the live graph and parameter values.
- Plugin windows (Carla hosts) from a desktop tray or `r7sctl window`.
- A structured event log (journal or JSON), xrun reports, `r7sctl logs`.
- `r7sctl system-check`: PipeWire/JACK, jalv, Carla, Wine, realtime
  settings, and which plugin formats this machine can run.

### Examples
- `examples/beatstep-303`: a hardware sequencer driving a 303 and drums.
- `examples/acid-house`: a 909 and two 303s split by MIDI channel, with a
  script that plays 8 bars and records the mix to a WAV.
- `examples/rig`: a guitar rig.
