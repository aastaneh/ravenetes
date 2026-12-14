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
- **VST3:** `r7sctl plugins list --vst3` lists Linux VST3s and Windows
  ones installed under Wine (`~/.wine/drive_c/Program Files/Common
  Files/VST3`; PLATFORM `win64 (wine)`). Use one with `vst3: NAME` on a
  `driver: carla` PluginHost. Prefer a Linux build over a Windows one;
  Windows plugins are experimental too, but they're still better than an
  App (parameters, CC mappings, windows).
- **VST2:** `r7sctl plugins list --vst2` lists Linux `.so` VST2s and
  Windows `.dll` ones under Wine (64- and 32-bit). Use one with
  `vst2: NAME` (the file name without `.so`/`.dll`) on a `driver: carla`
  PluginHost. Prefer LV2, then VST3, then VST2 when the same plugin comes in
  several formats.

If a plugin exists, write the rig with it, and tell the user you chose the
plugin over the standalone program, and why. Write an App only when there's
no plugin, or when the user asks for the standalone program explicitly.

For the preset the user asked for, use the plugin's own presets
(`r7sctl plugins inspect URI` lists LV2 presets, VST3 `.vstpreset` files,
and VST2 `.fxp`/`.fxb` files and built-in programs), not the App's MIDI
preset mechanism.
