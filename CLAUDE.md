# Ravenetes (r7s): notes for Claude Code

## Writing rig YAML for a program the user wants to run

When asked to put a program (a synth, an effect) into a rig, prefer a
plugin over an App. Apps are experimental (see README, "Standalone programs
(apps)"); plugins get live parameters, CC mappings, presets and windows on
Carla hosts.

Before writing `kind: App`, check whether the same instrument is installed
as a plugin:

- **LV2:** `r7sctl plugins search NAME` (e.g. `r7sctl plugins search helm`
  finds `http://tytel.org/helm`). Use it with `lv2: <URI>`.
- **VST3:** look for `NAME.vst3` in `~/.vst3`, `/usr/lib/vst3` and
  `/usr/local/lib/vst3`. Use it with `vst3: <path>` on a `driver: carla`
  PluginHost.

If a plugin exists, write the rig with it, and tell the user you chose the
plugin over the standalone program, and why. Write an App only when there's
no plugin, or when the user asks for the standalone program explicitly.

For the preset the user asked for, use the plugin's own presets
(`r7sctl plugins inspect URI` lists LV2 presets; VST3 presets are
`.vstpreset` files), not the App's MIDI preset mechanism.
