# Ravenetes (r7s)

> [!WARNING]
> **Use at your own risk.**
>
> - **Active development:** things will change and break.
> - **Vibe coded:** this software was written entirely with AI assistance. I
>   built it for my own enjoyment.
> - **Live use:** don't rely on it for a live performance or gig until you've
>   tested your exact rig, on your exact hardware, yourself.
>
> It comes **as-is, with no warranty of any kind**. You use it at your own
> risk.

**Declare your audio rig in YAML. r7s makes it real and keeps it that way.**

r7s is a Kubernetes-style host for audio plugins on Linux: LV2, VST3 and
VST2, and even Windows plugins through Wine. You describe the rig
declaratively:
- plugins
- their parameters
- MIDI knob mappings
- every cable between hardware and plugins

A daemon, `r7sd`, starts the plugins, wires them up in JACK/PipeWire, and
keeps them that way:
- crashed plugins restart
- pulled cables come back
- unplugged devices reconnect when you plug them back in

It replaces graphical patchbays like MOD/modep with something you can
version in git, diff, and apply over SSH. It runs on anything with Linux and
JACK, from a laptop to a Raspberry Pi with an audio HAT.

```
 rig.yaml ──► r7sctl apply ──► r7sd ──► jalv (one per plugin) ──► PipeWire/JACK ──► your hardware
                                 │
                                 └──► web UI (live graph), event log, MIDI CC mapping
```

What a rig looks like (excerpt from [`examples/beatstep-303/rig.yaml`](examples/beatstep-303/rig.yaml)):

```yaml
apiVersion: r7s/v1
kind: Device
metadata: {name: pro}
spec: {usb: "1c75:0287"}            # Arturia BeatStep Pro
---
apiVersion: r7s/v1
kind: Rig
metadata: {name: beatstep-303}
spec:
  plugins:
    - id: synth
      lv2: "http://distrho.sf.net/plugins/Nekobi"
      parameters:
        cutoff: {value: 40, cc: 10, channel: 11, device: pro}   # knob 1 moves the filter
    - id: verb
      lv2: "urn:zamaudio:ZamVerb"
      parameters: {master: -12, wetdry: 30}
  connections:
    midi:
      - {from: "pro:midi_capture", to: "synth:lv2_events_in"}
    audio:
      - {from: "synth:lv2_audio_out_1", to: "verb:lv2_audio_in_1"}
      - {from: "verb:lv2_audio_out_1",  to: "speakers:playback_l"}
```

---

## Contents

- [Install](#install)
- [First rig in five minutes](#first-rig-in-five-minutes)
- [Discovering your hardware](#discovering-your-hardware)
- [Installing LV2 plugins](#installing-lv2-plugins)
- [VST3 plugins](#vst3-plugins)
- [Standalone programs (apps)](#standalone-programs-apps) (experimental)
- [Writing rigs](#writing-rigs)
- [Day-to-day commands](#day-to-day-commands)
- [Web UI](#web-ui)
- [Plugin window tray](#plugin-window-tray)
- [Logs and troubleshooting](#logs-and-troubleshooting)
- [Running on a Raspberry Pi](#running-on-a-raspberry-pi)
- [Limitations](#limitations)
- [Roadmap](#roadmap)
- [Development](#development)

---

## Install

r7s is tested on Ubuntu 26.04 with PipeWire. Other distributions should work
if they have the same pieces.

### 1. System packages

```bash
sudo apt install pipewire-jack                 # JACK on top of PipeWire (most desktops have PipeWire)
sudo apt install meson ninja-build pkg-config gcc \
  libjack-jackd2-dev liblilv-dev libsuil-dev libserd-dev \
  libsord-dev libsratom-dev libzix-dev lv2-dev # to build jalv (next step)
```

### 2. A jalv that can change parameters live

r7s runs each plugin in [jalv](https://drobilla.net/software/jalv), driven
over stdin. **Ubuntu's jalv 1.8.0 silently ignores live parameter changes**,
and 1.8.2+ needs a newer lilv than Ubuntu ships. So build the patched 1.8.0
included here. It installs to `~/.local/opt/r7s-jalv`, alongside the system
jalv without replacing it:

```bash
third_party/jalv/build.sh
```

The patches and the bugs behind them are documented in
[`third_party/jalv/`](third_party/jalv/UPSTREAM.md).

### Optional: Carla, for plugin windows and VST3

r7s can also run plugins inside [Carla](https://kx.studio/Applications:Carla),
which lets a plugin show its own window while r7s keeps controlling it
(jalv can't do both), and runs VST3 plugins. You only need it on machines
that use a
`driver: carla` PluginHost (see [Writing rigs](#writing-rigs)). The distro
packages are enough; there's nothing to build:

```bash
sudo apt install carla python3-pyqt5   # Carla's engine, and the system Qt
```

`python3-pyqt5` is the system's Qt for Python. It comes with `carla`
anyway; it's listed because the [plugin window tray](#plugin-window-tray) uses it.
Ubuntu 26.04 ships Carla 2.5.10, which loads LV2 and VST3 plugins in r7s.

### 3. r7s itself

r7s isn't on PyPI yet, so install from this checkout with
[uv](https://docs.astral.sh/uv/):

```bash
uv tool install --editable .        # puts r7sctl and r7sd in ~/.local/bin
r7sctl system-check                 # checks everything above; fixes are printed inline
```

`--editable` means the installed tools run this checkout, so `git pull`
updates them.

Part of `system-check`'s output answers "what can I run here?",
one line per kind of plugin:

```
✓ LV2             398 installed in 2 of 4 paths (defaults); runs on jalv and Carla
✓ VST3            19 installed, runs on Carla
✓ VST2            34 installed, runs on Carla
✓ Windows 64-bit  2 in the Wine prefix; runs on Carla through Wine (experimental)
✓ Windows 32-bit  19 in the Wine prefix; runs on Carla through Wine (experimental)
· CLAP            no host runs CLAP yet (Carla 2.5.10 has no CLAP support)
```

A line that isn't ✓ names what's missing and how to install it. On a
Raspberry Pi or another ARM board, the Windows lines say they can't run
there (Carla's Wine bridges need an x86-64 PC), and VST3/VST2 plugins built
only for another CPU are counted, since they won't load.

### 4. Run the daemon

As a systemd user service, so it starts with your session:

```bash
mkdir -p ~/.config/systemd/user
cp packaging/systemd/r7sd.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now r7sd
r7sctl status
```

Or run `r7sd` in a terminal while you experiment. Either way, r7sd connects
to PipeWire through its JACK layer by itself (it re-runs itself under
`pw-jack`).

---

## First rig in five minutes

```bash
# 1. Find your hardware: these print ready-to-use Device resources
r7sctl audio ports -o yaml > devices.yaml
r7sctl midi devices -o yaml >> devices.yaml

# 2. Find plugins and get a ready-made YAML entry for one
r7sctl plugins search reverb
r7sctl plugins scaffold urn:zamaudio:ZamVerb --id verb

# 3. Write rig.yaml (a Rig + an ActiveRig; see "Writing rigs"), then:
r7sctl validate --live -f devices.yaml -f rig.yaml   # checks plugins, ports, values, hardware
r7sctl apply -f devices.yaml -f rig.yaml --wait      # starts it; waits until it's Ready
r7sctl describe rig my-rig                           # plugins, connections, events
r7sctl ui --open                                     # the live graph in your browser
```

Edit the YAML and `apply` again whenever you like. r7s changes only what you
changed: untouched plugins keep running without a gap.

---

## Discovering your hardware

r7s refers to hardware by **stable IDs** (USB/PCI vendor:product, or ALSA
card name), never by JACK port names, which change between boots and
machines.

### Audio interfaces

```bash
r7sctl audio ports
```
```
BUS  ID         DEVICE                                  DIRECTION  SELECTOR  CH  PORTS
pci  8086:51c8  Alder Lake PCH-P High Definition Audio  playback   Speaker   2   playback_FL, playback_FR
pci  8086:51c8  Alder Lake PCH-P High Definition Audio  capture    Mic2      2   capture_FL, capture_FR
```

`r7sctl audio ports -o yaml` prints Device resources you can paste straight
into a rig. A card with several outputs (speakers, HDMI…) gets a **selector**
(`playback: Speaker`) that picks one. Most USB interfaces have one input and
one output, so they need no selector.

### MIDI controllers

```bash
r7sctl midi devices                 # every MIDI device, with its ID and ports
r7sctl midi devices -o yaml         # as Device resources
```

### Which knob sends which CC?

```bash
r7sctl midi listen usb/1c75:0287 --as pro
```
Turn a knob and you get a line ready to paste onto a parameter:
```
{ cc: 10, channel: 11, device: pro }  # value 64
```

Or turn everything you care about in one go:

```bash
r7sctl midi sniff --timeout 30s     # summary of every control you touched, with ranges
```

Many controllers only send CCs in a particular mode. On an Arturia BeatStep
Pro, for example, press **CNTRL** first.

### How devices are identified

| In the Device spec | Use it for | Example |
|---|---|---|
| `usb: "vvvv:pppp"` | USB interfaces and controllers (`lsusb`) | `usb: "1235:8210"` |
| `serial: "…"` | two identical USB units | `serial: "Y8ABCDEF"` |
| `pci: "vvvv:pppp"` | built-in and PCI(e) sound cards (`lspci -nn`) | `pci: "8086:51c8"` |
| `alsa: name` | cards with no USB/PCI ID: Pi HATs, virtual cards | `alsa: pisound` |
| `capture:` / `playback:` | pick one endpoint of a multi-endpoint card | `playback: Speaker` |

Use exactly one of `usb`, `pci` or `alsa` per Device.

---

## Installing LV2 plugins

r7s isn't a package manager; install plugins however you like. It finds them
in these directories, in order:

| Path | What goes there |
|---|---|
| `~/.lv2/` | **your own downloads** (no sudo); the recommended place |
| `/usr/local/lib/lv2/` | system-wide manual installs (needs sudo) |
| `/usr/lib/lv2/`, `/usr/lib/<arch>/lv2/` | distro packages (`apt install …`); leave these to apt |

### From your distribution

```bash
sudo apt install lsp-plugins-lv2 zam-plugins x42-plugins dpf-plugins-lv2 calf-plugins
```

### Downloaded / precompiled plugins

An LV2 plugin is a **folder ending in `.lv2`** containing `manifest.ttl`,
other `.ttl` files and `.so` libraries. Copy the whole folder:

```bash
mkdir -p ~/.lv2
cp -r ~/Downloads/SomePlugin.lv2 ~/.lv2/
r7sctl plugins search someplugin           # shows up immediately
```

- **Folder depth:** it has to be `~/.lv2/SomePlugin.lv2/manifest.ttl`, not
  nested one level deeper.
- **Architecture:** match your CPU. `file ~/.lv2/SomePlugin.lv2/*.so` should
  say x86-64 on a PC, and aarch64 (or ARM for a 32-bit OS) on a Pi.
- **Libraries:** `ldd ~/.lv2/SomePlugin.lv2/*.so | grep "not found"` lists
  missing dependencies.
- **Pickup:** `r7sctl` picks new plugins up at once. The running daemon picks
  them up at your next `apply`, with no restart needed.

To use other directories, set them in a Config resource (`pluginPaths`), in
`~/.config/r7s/config.yaml`, in `$LV2_PATH`, or per command with
`--plugin-path`.

### Exploring a plugin

```bash
r7sctl plugins list --category Reverb
r7sctl plugins inspect urn:zamaudio:ZamVerb     # ports, parameters (ranges, units, labels), presets
r7sctl plugins scaffold urn:zamaudio:ZamVerb --id verb   # paste-ready YAML with ranges as comments
```

### Plugins with state (drum kits, samples, IRs): presets

Some plugins keep important settings outside their parameters: a drum
sampler's kit, a convolution reverb's impulse file, a JUCE plugin's internal
state. Set them once in the plugin's own window and save a preset:

```bash
pw-jack jalv.gtk3 https://github.com/psemiletov/drumlabooh   # pick a kit, then save a preset from the menu
r7sctl plugins inspect https://github.com/psemiletov/drumlabooh   # lists your preset
```

Then reference the preset in the rig, by label or URI:

```yaml
- id: drums
  lv2: "https://github.com/psemiletov/drumlabooh"
  preset: my-drum-kit
```

`preset:` and `parameters:` work together:
- **Preset values come first.** The preset's control values become the
  plugin's starting point.
- **Your values win.** Anything in `parameters` overrides the preset.
- **Changing the preset** restarts only that plugin.

---

## VST3 plugins

Linux VST3 plugins run on a [Carla host](#pluginhost-optional-how-plugins-run)
(install Carla first). Many packages ship them, e.g.
`sudo apt install dpf-plugins-vst3 lsp-plugins-vst3`; downloaded ones go in
`~/.vst3`. r7s looks in `$VST3_PATH`, or `~/.vst3`, `/usr/local/lib/vst3`
and `/usr/lib/vst3`.

```bash
r7sctl plugins list --vst3                    # installed VST3 bundles
r7sctl plugins inspect vst3:ZamVerb           # ports and parameters
r7sctl plugins scaffold vst3:ZamVerb --id verb
```

```yaml
- id: verb
  vst3: ZamVerb                 # a bundle name in the VST3 paths, or an absolute path
  host: carla                   # a PluginHost with driver: carla
  ui: true
  parameters:
    wet_dry: 0.3                # "Wet / Dry"
    master_level: 0.5           # "Master level (dB)"; 0.5 is the middle of its range
```

How VST3s differ from LV2 in a rig:
- **Parameter names** come from the plugin's own names: "Wet / Dry" becomes
  `wet_dry`. `plugins inspect` lists them.
- **Parameter values are 0 to 1,** a position within the parameter's range
  (VST3's own convention), not dB or Hz. `plugins inspect` shows the unit
  each one controls. CC mappings work the same way.
- **Ports** are `input_1`, `input_2`, `output_1`, … and `midi_in`.
- **Presets are `.vstpreset` files** (see below), not LV2 preset labels.
- **Windows-only plugins** run through Wine; see below.
- **VST2 plugins** work the same way, with `vst2:`; see below.

### Saving a VST3's sound: presets

Much of a synth's sound lives outside its parameters: Vital's wavetables,
modulation routings, the patch you picked in its browser. To keep it, set
the sound up in the plugin's window, then save the running plugin's state:

```bash
r7sctl preset save syn thunk          # syn: the plugin's id in the active rig
```

That writes a standard `.vstpreset` to
`~/.vst3/presets/<Vendor>/<Plugin>/thunk.vstpreset` (other VST3 hosts find
it there too; `--path FILE` puts it elsewhere, `--force` replaces one).
Then load it whenever the plugin starts:

```yaml
- id: syn
  vst3: Vital
  preset: thunk                 # a name in the plugin's preset folder, or a path to a .vstpreset
  parameters:
    volume: 0.6                 # values you set still win over the preset's
```

- **Parameters you don't set keep the preset's values.** (With no preset,
  they start at the plugin's defaults.)
- **Changing `preset:`** restarts only that plugin.
- **Re-saving over the preset a running plugin uses** doesn't reload it;
  it already has that state.
- `.vstpreset` files from other hosts and vendors work too, as long as
  they're for the same plugin; `validate --live` checks that.
- `r7sctl plugins inspect vst3:Vital` lists the presets it finds.

The first time r7s sees a VST3 (or after it's upgraded) it loads it once in
Carla to read its ports and parameters, which takes a second or two; the
result is cached in `~/.cache/r7s/vst3`.

### Windows plugins (Wine, experimental)

Many great free plugins are Windows-only. Carla can run Windows VST3 and
VST2 plugins through Wine, and r7s uses that: in a rig they look like any
other plugin (parameters, CC mappings, MIDI, windows, the tray).

1. **Install Wine and Carla's Windows bridge:**

   ```bash
   sudo apt install wine wine64 wine32:i386 carla-bridge-wine64
   ```

   On Ubuntu 26.04, `carla-bridge-wine64` fails to install because it
   collides with links `carla-lv2` already has. Install it with:

   ```bash
   sudo dpkg -i --force-overwrite /var/cache/apt/archives/carla-bridge-wine64_*.deb
   ```

   `r7sctl system-check` checks Wine and the bridge, and says what's missing.

2. **Install the plugin with its Windows installer:** `wine Setup.exe`, and
   click through. Installers put VST3s in
   `~/.wine/drive_c/Program Files/Common Files/VST3`, which r7s searches
   after the Linux folders (`$WINEPREFIX` if you use another prefix).

3. **Use it by name:**

   ```bash
   r7sctl plugins list --vst3          # PLATFORM shows win64 (wine)
   r7sctl plugins inspect vst3:ValhallaSupermassive
   ```

   ```yaml
   - {id: verb, vst3: ValhallaSupermassive, host: carla, parameters: {mix: 0.3}}
   ```

Each Windows plugin runs in its own Wine process. The first one to start
also starts Wine's server, which can take a few seconds. Expect some
plugins to misbehave under Wine. Not yet supported:
- **Saving presets** with `r7sctl preset save`. It needs the plugin's class
  ID, which r7s can't read from a Windows plugin. Loading `.vstpreset`
  files works.

32-bit Windows plugins work as well; see VST2 below for the extra packages.

### VST2 plugins

VST2 plugins work like VST3s, with a `vst2:` key on a Carla host: Linux ones
(`.so`) and Windows ones (`.dll`, 64- or 32-bit, through Wine as above). A
VST2's name is its file name without `.so`/`.dll`:

```bash
r7sctl plugins list --vst2                    # NAME, PLATFORM, PATH
r7sctl plugins inspect 'vst2:Delay Lama'
```

```yaml
- {id: lama, vst2: Delay Lama, host: carla, parameters: {vowel: 0.3}}
- {id: verb, vst2: MVerb-vst, host: carla, parameters: {mix: 0.4}}
```

r7s looks in `$VST_PATH`, or `~/.vst`, `/usr/local/lib/vst`, `/usr/lib/vst`,
then the Wine prefix's `Common Files/VST2`, `VSTPlugins` and
`Steinberg/VstPlugins` folders under `Program Files` and `Program Files
(x86)`, including their subfolders. A Windows VST2 that comes as a bare
`.dll` (no installer) goes in `~/.wine/drive_c/Program Files/Common
Files/VST2` if it's 64-bit, or `Program Files (x86)/Common Files/VST2` if
it's 32-bit; `plugins list --vst2` shows which it is.

**32-bit Windows plugins** (many free ones from the 2000s) also need Carla's
32-bit bridge, and Wine's 32-bit part (`wine32:i386`, installed above):

```bash
sudo apt install carla-bridge-win32 carla-bridge-wine32
```

r7s runs them with Wine's 32-bit loader, through a small launcher it writes
in `$XDG_RUNTIME_DIR/r7s-wine` (Ubuntu's `wine` runs 32-bit programs in a way
Carla's bridge can't use).

#### VST2 presets (.fxp, .fxb)

`preset:` on a VST2 takes an `.fxp`/`.fxb` file, or one of the plugin's own
programs by name (`plugins inspect` lists both):

```yaml
- {id: lama, vst2: Delay Lama, preset: Dorje}            # a built-in program
- {id: lama, vst2: Delay Lama, preset: Chant}            # ~/.vst/presets/AudioNerdz/Delay Lama/Chant.fxb
- {id: uno, vst2: TAL-U-No-62, preset: ~/presets/TAL-U-NO-62/80sBrassSaw_-_01.fxp}
```

A name is looked up in `~/.vst/presets/<Vendor>/<Plugin>/` (then
`/usr/local/share/vst/presets` and `/usr/share/vst/presets`); a path can be
anywhere. `r7sctl validate --live` checks that the file belongs to the
plugin. As with VST3s, the rig's `parameters` apply on top of the preset.

Save a running VST2's sound (everything set in its window) with
`r7sctl preset save lama Chant`: it goes in that folder as `Chant.fxb` (the
plugin's state) or `Chant.fxp` (its parameter values), whichever the plugin
supports. This works for Windows plugins too.

---

## Standalone programs (apps)

> **Experimental.** Apps are other people's programs, each with its own
> ideas about audio, MIDI, windows and saving, so expect corner cases. If
> the instrument is also installed as an LV2 or VST3 plugin (Helm is, as
> `http://tytel.org/helm`), use the plugin: you get live parameters, CC
> mappings, presets and windows. `kind: App` may change in later versions.

Some instruments aren't plugins: they're programs with their own window,
like the [fm1-emu](https://github.com/joakimeriksson/fm1-emu) FM-1 emulator.
r7s can still put them in a rig. Describe the program once with `kind: App`:

```yaml
apiVersion: r7s/v1
kind: App
metadata: {name: fm1}
spec:
  command: [~/.local/opt/fm1-emu/fm1-live, --fwsc, ~/src/deviant/app/build/deviant.fwsc,
            --midi, "{midi}", --flash, "{state}/flash.bin"]
  audio: {outputs: [output_FL, output_FR]}   # its ALSA playback, as JACK ports
  midi: {}                                   # it reads MIDI from the ALSA sequencer
  stopTimeout: 5                             # seconds to save and quit when r7s closes it
```

Then use it in a rig with `app:` in place of `lv2:`/`vst3:`, and cable it
like any plugin:

```yaml
  plugins:
    - {id: fm1, app: fm1}            # ui: false = don't start it with the rig
  connections:
    midi:  [{from: "keys:midi_capture", to: "fm1:midi_in"}]
    audio: [{from: "fm1:output_FL", to: "speakers:playback_1"},
            {from: "fm1:output_FR", to: "speakers:playback_2"}]
```

- **The command** can use `{midi}` (the sequencer port r7s makes for it;
  pass it to the program's "MIDI input" option), `{state}` (a folder of its
  own under r7sd's state directory, for files it saves), `{client}` and
  `{id}`. `~` is expanded.
- **Audio** goes through PipeWire's ALSA plugin, named `r7s-<id>` and not
  connected anywhere until your rig says so.
- **MIDI** goes over the ALSA sequencer: r7s connects your Device's MIDI
  straight into the program's own input, and keeps it connected across
  hotplugs and restarts. Programs that open every MIDI input themselves
  (Helm and other JUCE programs) don't need `{midi}`: r7s finds their input
  by process. They pick their inputs at startup, so restart them after
  plugging in a new controller.
- **The window is the program.** Closing it quits the program, and r7s
  treats that as you closing it, not a crash: it shows as `Closed`, isn't
  restarted, and doesn't make the rig Degraded. Start it again from the
  [tray](#plugin-window-tray) or with `r7sctl window open fm1`. If it
  crashes (a non-zero exit), it's restarted like any plugin.
- **Hiding isn't quitting.** Unchecking it in the tray (or
  `r7sctl window close fm1`) hides the window; the program keeps running,
  playing and holding its state, and checking it brings the same window
  back. Closing the window from your window manager quits the program
  instead (it gets the same request as any window close), so use the tray
  to put an app out of the way.
- **Stopping is polite.** When r7s stops an app (a rig change, `ui: false`,
  r7sd shutting down), it first closes its window the way your
  window manager would, so the program can save, then waits `stopTimeout`
  seconds before SIGTERM.
- Apps have no `parameters`; control them over MIDI, or with presets.

### App presets

An App can name sounds that a rig picks with `preset:`. Use absolute
messages such as a program change, not "turn the knob +8": the program may
remember where it was last time.

```yaml
kind: App
spec:
  # ...command, audio, midi as above
  presets:
    vowels: {program: 8}                         # deviant: slot 9 (program changes count from 0)
    dark-vowels: {program: 8, cc: {74: 40}}      # then CCs (74: cutoff), in order
    bank-b: {bank: 1, program: 0, channel: 2}    # bank = CC 0/32; channel defaults to 1
    raw: {midi: ["F0 7D 01 F7"]}                 # any other message, in hex
    dx7: {args: [--syx, ~/banks/dx7.syx]}        # flags added to the command
  presetDelay: 1        # seconds to let it boot after it opens its MIDI input (default 1)
---
kind: Rig
spec:
  plugins:
    - {id: fm1, app: fm1, preset: vowels}
```

Helm, for example, selects patches with CC 0 (the bank folder), CC 32 (the
category) and a program change (the patch), each counted from 0 in
alphabetical order. `bank: 5` sends CC 0 = 0 and CC 32 = 5:

```yaml
kind: App
metadata: {name: helm}
spec:
  command: [/usr/bin/helm]
  audio: {outputs: [output_FL, output_FR]}
  midi: {}
  presets:
    oz-gold: {bank: 5, program: 29}   # Factory Presets / Lead / OZ Gold
```

- **MIDI presets** are sent from r7s's own port for the app (the one `{midi}`
  names), so they work without a keyboard connected. The App needs `midi:`.
  They're sent after every start or restart, once `presetDelay` has passed;
  an `apply` that changes `preset:` sends the new one at once, without
  restarting the program. Hiding and showing the window doesn't resend.
- **`args` presets** change the command line, so switching to or from one
  restarts the program.
- The preset sets the starting sound; changes you make afterwards stand.
  `r7sctl describe rig` shows it (`preset vowels`, or why it's pending), and
  the log records `PresetLoaded`.

---

## Writing rigs

A rig file is one or more YAML documents of four kinds.

### `Device`: a piece of hardware

See [How devices are identified](#how-devices-are-identified).

**Hardware synths: presets.** A Device can name its sounds, and a rig
picks one. r7s sends it to the device's MIDI input when the rig starts, and
again whenever you plug the device back in:

```yaml
kind: Device
metadata: {name: fm1}
spec:
  usb: "1209:0001"
  presets:
    glass: {program: 21}                  # preset 22 on the synth (program changes count from 0)
    dark-glass: {program: 21, cc: {74: 40}}
  presetDelay: 1                          # seconds to let it boot after it appears (default 1)
---
kind: Rig
spec:
  devices:
    - {device: fm1, preset: glass}
```

A preset is MIDI, the same as an [App preset](#app-presets): `channel`
(default 1), `bank`, `program`, `cc` and raw `midi`. It goes to the
device's first MIDI input, with no MIDI connection needed in the rig.
Changes you make on the synth afterwards stand until the rig changes the
preset or the device reappears. `r7sctl describe rig` shows each one as
Sent or Waiting, with the reason.

### `Rig`: plugins, parameters and cables

```yaml
apiVersion: r7s/v1
kind: Rig
metadata: {name: guitar-rig}
spec:
  plugins:
    - id: drive                                 # your name for it (used in connections)
      lv2: "http://drobilla.net/plugins/mda/Overdrive"
      parameters:
        drive: 0.6                              # plain value
        muffle: {value: 0.2, cc: 16, device: midimix}             # value + knob
        output: {value: 0.5, cc: 17, channel: 1, device: midimix, min: 0.2, max: 0.8}
    - id: verb
      lv2: "urn:zamaudio:ZamVerb"
      preset: Default                           # optional: restore a preset first
      bundle: ./plugins/ZamVerb.lv2             # optional: ship a plugin with the rig
  connections:
    audio:
      - {from: "scarlett:capture_1",    to: "drive:left_in"}
      - {from: "drive:left_out",        to: "verb:lv2_audio_in_1"}
      - {from: "verb:lv2_audio_out_1",  to: "scarlett:playback_l"}
    midi:
      - {from: "midimix:midi_capture",  to: "synth:event_in"}
```

**Parameters:**
- **Which name:** use the plugin's port symbol (shown by `inspect` and
  `scaffold`), in the plugin's own units.
- **Value types:** a number, `true`/`false` for toggles, or a label for
  named values (`mode: Lead`).
- **Validation:** values are checked against the plugin's ranges.

**Knob mappings:**
- **The mapping:** `cc` is 0–127; `channel` is 1–16 (leave it out to accept
  any channel); `device` is a Device name.
- **Ranges:** `min`/`max` default to the parameter's full range.
  Logarithmic, integer, toggle and named-value parameters scale sensibly.
- **Knobs stay put:** a knob's position persists, and r7s won't snap it back.
  Only editing that value in the YAML overrides it.

**Port names:**

| Endpoint | Means |
|---|---|
| `drive:left_in` | plugin `drive`, port `left_in` (port names from `inspect`) |
| `scarlett:capture_1` … `capture_N` | device input channels (`capture_l`/`capture_r` = 1/2) |
| `scarlett:playback_1` … | device output channels (`playback_l`/`playback_r` = 1/2) |
| `midimix:midi_capture` | MIDI coming *from* a device (`midi_capture_2` for a second port) |
| `midimix:midi_playback` | MIDI going *to* a device |
| `usb/1235:8210/capture_1` | inline hardware, no Device needed |

Connecting two outputs to one input mixes them, and one output can feed many
inputs.

**Routing MIDI by channel:** a MIDI connection carries every channel. To
give each instrument its own channel (e.g. a sequencer's tracks), put a
channel filter between them, such as `x42-plugins`' **MIDI Simple Channel
Filter** (`http://gareus.org/oss/lv2/midifilter#onechannelfilter`). The
[beatstep example](examples/beatstep-303/rig.yaml) does exactly this.

### `ActiveRig`: which rig is playing

```yaml
apiVersion: r7s/v1
kind: ActiveRig
metadata: {name: current}
spec: {rig: guitar-rig}
```

Keep several Rigs stored and switch by applying a different ActiveRig. r7s
keeps plugins that both rigs share running across the switch.

### `PluginHost` (optional): how plugins run

A PluginHost names the program that runs plugins (its **driver**) and that
program's settings. Rigs pick one by name, the way a Kubernetes pod picks a
`RuntimeClass`. You don't need one to get started: r7s always has a built-in
host called `jalv`.

```yaml
apiVersion: r7s/v1
kind: PluginHost
metadata: {name: jalv}          # same name as the built-in host, so it replaces it
spec:
  driver: jalv                  # jalv | carla (mod-host is planned)
  jalv:
    path: ~/.local/opt/r7s-jalv/bin/jalv
---
apiVersion: r7s/v1
kind: PluginHost
metadata: {name: carla}
spec:
  driver: carla                 # needs Carla installed (see Install)
  display: auto                 # auto | always | never: may plugins open windows?
  carla:
    process: perPlugin          # perPlugin (default): one Carla per plugin | shared
```

To give a plugin its window, run it on a Carla host and set `ui: true`:

```yaml
    - id: verb
      lv2: "urn:zamaudio:ZamVerb"
      host: carla
      ui: true                  # open its window when it starts
```

`ui: true` means "open the window at start". Any plugin on a Carla host
that has a native UI can have its window opened or closed later, from the
[tray](#plugin-window-tray) or with `r7sctl window open|close NAME`; that's
live only, like turning a knob, and your YAML doesn't change. A window you
close stays closed until you reopen it, an apply changes `ui` (or
`display`), or the plugin restarts. `ui` and `display` changes are applied
without restarting the plugin.
Rigs still name LV2 ports by their symbols on Carla hosts; r7s translates
them to Carla's port names. Carla hosts also run [VST3 plugins](#vst3-plugins). By default (`process:
perPlugin`) each plugin runs in a Carla process of its own, so a crash stops
one plugin and r7s restarts it while the rest of the rig plays on. That
costs about 15 MB of memory and 1.5 % of a CPU core per plugin. On a small
machine, `process: shared` runs all of a host's plugins in one Carla
process instead; then a crash restarts all of them together (one
`HostCrashed` event). Windows plugins still get a process of their own on a
`shared` host, since Carla's Wine bridge code is the likeliest to crash.
Stick with `perPlugin` unless you're short of memory.

Which host runs a plugin? The first of these that is set:
1. `host:` on the plugin
2. `host:` on the Rig
3. `defaultHost` in Config
4. the built-in `jalv`

Like Devices, PluginHosts describe one machine. Leave `host:` out of rigs
unless a rig really needs a particular host; then the same rig runs on each
machine with whatever host that machine sets as its default.

### `Config` (optional)

```yaml
apiVersion: r7s/v1
kind: Config
spec:
  defaultHost: jalv                       # PluginHost for rigs and plugins without host:
  pluginPaths: [~/.lv2, /usr/lib/lv2]     # override plugin search paths
  log:
    backend: auto                         # auto | journal | file
    midiCC: false                         # true: log every knob value (verbose)
  ui:
    enabled: true
    listen: 127.0.0.1:7377                # 0.0.0.0:7377 to expose the read-only UI on your LAN
```

More examples: [`examples/`](examples/), including
[`acid-house`](examples/acid-house/rig.yaml): a 909 and two 303s split by
MIDI channel, with a reverb send and a distortion (Linux and Windows
plugins in one rig), and a script that plays 8 bars into it and records the
mix to a WAV. The full design, including
reconcile semantics and why each choice was made, is in
[`docs/DESIGN.md`](docs/DESIGN.md).

---

## Day-to-day commands

| Command | What it does |
|---|---|
| `r7sctl apply -f FILE… [--wait] [--dry-run]` | validate and apply; only changes are applied |
| `r7sctl diff -f FILE…` | what `apply` would change (exit 1 if anything) |
| `r7sctl get [rigs\|devices\|hosts\|all] [-o yaml]` | what's stored, with live status |
| `r7sctl describe rig NAME` | plugin states and hosts, connections (with reasons), recent events |
| `r7sctl describe host NAME` | a PluginHost's binary, running plugins, problems and events |
| `r7sctl snapshot RIG > saved.yaml` | the rig with **current knob positions**: save a sound |
| `r7sctl delete rig NAME` / `delete -f FILE` | remove (refused if something still refers to it) |
| `r7sctl status` | daemon, JACK, plugin hosts and web UI at a glance |
| `r7sctl ui [--open]` | the web UI's address |
| `r7sctl window list` / `window open\|close NAME` | plugin windows (Carla hosts); live only |
| `r7sctl preset save PLUGIN NAME` | save a running VST3's state as a `.vstpreset` |
| `r7sctl tray` | the plugin window tray icon |
| `r7sctl logs [-f] [-p err] [-u plugin/NAME]` | the event log |
| `r7sctl system-check` | is everything installed and working? |
| `r7sctl validate [--live] -f FILE…` | check without applying; `--live` also checks plugins and hardware |

Every command takes `-o json`. Files can be directories (`-R` to recurse) or
`-` for stdin.

---

## Web UI

`r7sctl ui --open` opens a **read-only** live view:
- **The signal graph:** hardware inputs on the left, plugins in signal
  order, outputs on the right, with problems highlighted (crashed plugins,
  missing devices, cables that can't connect, with the reason).
- **Details panel:** click a plugin to see every parameter, its **live
  value as you turn knobs**, the value in your YAML, and which knob controls
  it.
- **Views:** "Plugins" shows one box per plugin; "Ports" shows every cable.
- **Live events** as they happen.

It listens on `localhost:7377` only, unless you set `Config.spec.ui.listen`.
That's r7s's only network port: Carla's own OSC remote-control server,
which would otherwise listen on every interface, is turned off.
To view a headless Pi from your laptop:

```bash
ssh -L 7377:localhost:7377 pi      # then open http://localhost:7377
```

---

## Plugin window tray

For plugins on a [Carla host](#pluginhost-optional-how-plugins-run), a tray
icon gets their windows back after you close them. It also lists
[apps](#standalone-programs-apps): for them, unchecking hides the window
while the program keeps playing, and checking shows it again (or starts the
program if you quit it):

```bash
r7sctl tray                        # runs in the foreground
```

- **The icon** shows the active rig's health: green Ready, yellow
  Progressing, red Degraded, grey when there's no active rig or r7sd isn't
  running. Hover for the rig's name and xrun count.
- **The menu** lists the active rig's plugins. A checkmark means the window
  is open; click to open or close it. Plugins that can't have a window are
  greyed out with the reason (`headless: jalv`, `no window`). There's also
  **Open web UI**.
- **It only opens and closes windows.** Nothing in the tray changes your
  rig or your YAML; that stays in `apply`.

It needs the system's Qt for Python (`sudo apt install python3-pyqt5`) and
runs under `/usr/bin/python3`. It works with the classic X11 tray (i3bar,
XFCE) and the newer D-Bus one (KDE, GNOME with the AppIndicator extension).
To start it with your session, add `exec --no-startup-id r7sctl tray` to
your i3 config, or an autostart entry on other desktops.

---

## Logs and troubleshooting

```bash
r7sctl system-check                # start here
r7sctl logs -p warning --since today
r7sctl logs -f -n 0                # watch live: crashes, xruns, devices, applies
r7sctl logs -u plugin/drums        # one plugin's history
r7sctl logs -t xrun                # audio dropouts, with DSP load
```

Events go to the systemd journal (`journalctl --user -t r7sd` works too), or
to `~/.local/state/r7s/events.jsonl` where there's no journal.

| Symptom | Likely cause |
|---|---|
| Knob mappings do nothing | The controller isn't sending CCs (wrong mode or channel). Check with `r7sctl midi listen`. |
| Turning a knob also changes a synth's volume or filter | MIDI connections pass *all* messages, including mapped CCs. The synth may respond to that CC itself (CC 7 is volume). Use a different CC, or a MIDI filter. |
| A sampler or drum plugin is silent | It has no kit or samples loaded. Save a preset with them and use `preset:`. |
| `system-check`: jalv "ignores live parameter changes" | You're on distro jalv 1.8.0. Run `third_party/jalv/build.sh`. |
| A device shows `PRESENT no` | Unplugged, or the wrong ID/selector. `r7sctl describe device NAME` says why; it reconnects by itself when it appears. |
| An xrun "during a graph change" | Normal: PipeWire hiccups once when plugins start or stop. Xruns *without* that note mean real overload. |

---

## Running on a Raspberry Pi

r7s is architecture-independent (Python, plus a jalv you build on the Pi).

- **Install:** the same steps as above. `third_party/jalv/build.sh` builds
  natively on the Pi.
- **Audio HATs** (Pisound etc.) have no USB/PCI ID: use `alsa: <card name>`
  (see `r7sctl audio ports` / `cat /proc/asound/cards`).
- **Plugins:** install ARM builds (`aarch64`, or `armhf` on a 32-bit OS).
- **Driving it from your laptop:**
  ```bash
  ssh pi r7sctl apply -f - < rig.yaml
  ssh pi r7sctl logs -f -n 0
  ```
- **Performance:** `r7sctl system-check` flags missing realtime priority
  and the CPU frequency governor (`performance` avoids xruns).

---

## Limitations

- **Plugin windows need Carla.** On jalv hosts plugins run headless: jalv
  can't show a plugin's own GUI and still take live parameter changes. Run
  the plugin on a `driver: carla` PluginHost instead.
- **Apps are experimental**, and the App schema may change. Prefer a
  plugin when the instrument has one.
- **Apps need a window manager that honours WM_DELETE_WINDOW** for a polite
  close (any X11 one does); otherwise r7s falls back to SIGTERM, and a
  program that only saves on window close won't save.
- **LV2, plus VST3 and VST2 on Carla hosts.** VST3s and VST2s take 0–1 parameter values;
  Windows plugins (VST3 and VST2, 64- and 32-bit) run through Wine
  (experimental). A VST2 bank (`.fxb`) loads one program into a Linux
  plugin. CLAP is reserved in the
  schema; see the roadmap.
- **PipeWire for hardware.** Under plain jackd, plugins and plugin-to-plugin
  cables work, but hardware connections can't be resolved.
- **The web UI is read-only by design.** Changes go through YAML.
- **Mapped knobs and MIDI connections overlap.** A CC mapping doesn't remove
  that CC from MIDI connections; see troubleshooting.

---

## Roadmap

Planned or under consideration, roughly in priority order:

- **Rig banks and Program Change:** switch rigs (or parameter "Scenes"
  within a rig) from a foot controller's program changes.
- **VST3 parameter values in the plugin's own units** (dB, Hz) instead
  of 0–1.
- **CLAP** with a newer Carla.
- **mod-host driver:** a single-process headless engine for small
  devices.
- **MIDI filtering on connections** (e.g. `channels: [10]`), without a
  separate filter plugin.
- **`r7sctl restart plugin/NAME`**, and a clean restart that isn't logged as
  a crash.
- **Hardware resolution under plain jackd.**
- **`apply --prune`**, to remove stored resources that aren't in the files
  being applied.
- **PyPI packaging** (`pip install r7sctl`) and Pi images.
- **Upstream jalv fixes**, so the patched build becomes unnecessary (see
  [`third_party/jalv/UPSTREAM.md`](third_party/jalv/UPSTREAM.md)).

---

## Development

```bash
uv sync
uv run pytest                        # Python tests (no audio stack or plugins needed)
node --test tests/js/*.test.mjs      # web UI layout tests
uvx ruff check src tests
```

The tests use fakes for jalv, JACK, PipeWire, sysfs and the ALSA sequencer,
plus small LV2 fixture bundles, so they run anywhere.
GitHub runs all three on every push and pull request.

**Releasing:** bump `version` in `pyproject.toml`, add a `## X.Y.Z`
section to `CHANGELOG.md`, commit, then push a tag:

```bash
git tag v0.2.0 && git push origin v0.2.0
```

GitHub Actions (`.github/workflows/release.yml`) then checks that the tag,
the version and the changelog agree, runs the tests, builds the sdist and
wheel, signs them with build provenance, and publishes the release with the
changelog section as its notes. A tag with a hyphen (`v0.2.0-rc1`) makes a
prerelease; a public release is never replaced.

| Path | What's there |
|---|---|
| `src/r7s/` | CLI (`cli*.py`), daemon (`daemon.py`, `api.py`), reconciler, hardware (`hw/`), LV2 metadata (`lv2/`), web UI (`ui/`) |
| `docs/DESIGN.md` | design, decisions and their reasons |
| `examples/` | example rigs |
| `third_party/jalv/` | patched jalv build, and upstream bug write-ups |
| `packaging/systemd/` | the `r7sd` user service |

---

## License

[MIT](LICENSE). The patches in `third_party/jalv/` modify jalv, which is
ISC-licensed.
