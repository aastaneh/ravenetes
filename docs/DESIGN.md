# Ravenetes (r7s)

YAML-driven LV2/JACK audio plugin host: a Kubernetes-inspired replacement for
the MOD/modep graphical patchbay.

## Status

Design settled (2026-11-15). Phases 1 (schema, validation, plugin discovery),
2 (daemon, jalv backend, hardware resolution, reconciler) and 3 (MIDI:
hardware resolution, CC mapping, discovery tools), 4 (event log, xruns,
`logs`, `system-check`) and 5 (web UI, hotplug) implemented.

Plugin hosts (the `PluginHost` kind, see below) implemented 2026-12-04 with
the jalv driver. The carla and mod-host drivers are accepted by the schema
but rejected by validation until they exist, and the parts of the design
that only apply to them (shared-process crashes, `NoDisplay`, `HostStarted`)
come with those drivers. The Carla spike passed on 2026-12-04 (see Execution
modes). The Carla driver is implemented for LV2 plugins (2026-12-04). The
desktop tray and window API (`r7sctl tray`, `r7sctl window`) followed the
same day, then native Linux VST3 plugins on Carla hosts (see VST3 metadata).

## Motivation

- MOD/modep only runs on ARM32 (Blokas Pi hardware).
- A graphical patchbay is fragile and can't be version-controlled.
- YAML as the source of truth is git-native, reproducible and scriptable.

## Core concept

You declare your audio rig in YAML. A reconciler daemon applies it to a live
JACK/PipeWire + LV2 stack, and a read-only web UI renders the signal graph.
That is all r7s does.

## Architecture

```
rig YAML (files, directories, stdin)
      │  r7sctl apply / validate / diff / get / delete
      ▼
r7sd API  (HTTP over Unix socket: $XDG_RUNTIME_DIR/r7s.sock)
      │  admission: tier 1 (structural) + tier 2 (environmental)
      ▼
state store  (~/.local/state/r7s/: desired resources, last-applied)
      │
      ▼
reconciler  (diff desired vs. observed → minimal action plan)
      │
      ▼
plugin hosts, picked per plugin by PluginHost: jalv (v1) | carla | mod-host (later)
      │
      ▼
JACK API (PipeWire's JACK via pw-jack, or jackd)
      │
      ▼
audio + MIDI hardware
```

- `r7sctl`: the CLI. Discovery and offline validation run locally. Commands
  that change state talk to `r7sd`.
- `r7sd`: the daemon, run as a systemd user unit. It owns the state store,
  the reconciler, the plugin host processes, its own JACK client (for connection
  management and MIDI CC mapping), the event log, and the web UI.
- Remote use goes over ssh: `ssh pi r7sctl apply -f - < rig.yaml`.

## Resources

All resources share the Kubernetes envelope:

```yaml
apiVersion: r7s/v1
kind: <Kind>
metadata:
  name: <dns-label-ish name>
spec: {...}
```

Names are unique per kind. A reference resolves against everything applied,
not just the current file.

### Device

JACK/PipeWire port names are an implementation detail that r7s owns. Users
refer to hardware by stable bus IDs, and r7s resolves them to current port
names at apply time. It re-resolves on daemon startup and on udev events.

```yaml
apiVersion: r7s/v1
kind: Device
metadata:
  name: scarlett
spec:
  usb: "1235:8210"        # vendor:product from lsusb
  serial: "Y7XXXXXX"      # optional: tells identical units apart
---
apiVersion: r7s/v1
kind: Device
metadata:
  name: builtin
spec:
  pci: "8086:a171"        # from lspci
```

Exactly one of `usb`, `pci` or `alsa` is required. `alsa: pisound` is the
ALSA card id from `/proc/asound/cards`. Use it for cards with no USB or PCI
ID: I2S HATs like Pisound, onboard codecs, virtual cards. `serial` applies
only to `usb`.

**Endpoint selectors.** One card can expose several PipeWire endpoints. A
laptop's HDA controller, for example, has Speaker, HDMI1–3, Mic1 and Mic2.
`capture:` and `playback:` pick one per direction:

```yaml
spec:
  pci: "8086:51c8"
  capture: Mic2           # UCM endpoint name, node nick, or description
  playback: Speaker
```

- A direction with exactly one endpoint needs no selector, which covers most
  USB interfaces.
- If a direction is ambiguous, its edges stay Unresolved and the reason lists
  the choices. `apply` warns about it only when some rig uses that side.
- Two endpoints of one card mean two Devices (e.g. `laptop-mic`,
  `laptop-speaker`).
- `r7sctl audio ports -o yaml` prints ready-made Devices with selectors.
- Selectors match exactly first (case-insensitive), then by unique substring.

**Resolution is PipeWire-only in v1.** r7s matches the PipeWire Device object
on `device.bus` + `device.vendor.id`/`device.product.id` (+ `device.serial`;
the bare serial or udev's `Vendor_Model_SERIAL` form both match), then the
node, then its physical non-monitor ports in `port.id` order. The JACK name
is `<node.description>:<port.name>`. Under plain jackd, device edges are
Unresolved, while plugins and plugin-to-plugin edges still work.

**MIDI ports.** One physical device is found across two sources, joined on
the ALSA card number:

- the PipeWire Device, which carries `api.alsa.card`
- the sysfs card, `/sys/class/sound/cardN` with its `device` link walked up to
  `idVendor`/`idProduct`/`serial` or the PCI `vendor`/`device`

sysfs matters because a MIDI-only controller has no PCM, so PipeWire creates
no Device object for it.

- **Port list:** the device's MIDI ports are the ALSA sequencer ports whose
  client has that `card_id` (via alsa-midi), sorted by client:port.
  `midi_capture_<n>` is the n-th readable port and `midi_playback_<n>` the
  n-th writable one.
- **Fallback:** without the sequencer API, the kernel's numbering is used:
  client = 16 + 4·card + i (`seq_clientmgr.c`).
- **JACK names:** from PipeWire's sequencer bridge, whose ports have
  `object.path = alsa:seq:…:client_C:capture_P`. The name is
  `<bridge node.name>:<port.name>`, e.g.
  `Midi-Bridge:MIDI Mix MIDI 1 (capture)`.

**Canonical device port names** (r7s maps these to real ports):

| Name | Type | Direction |
|---|---|---|
| `capture_<n>` (1-based); `capture_l` = 1, `capture_r` = 2 | audio | source |
| `playback_<n>`; `playback_l` = 1, `playback_r` = 2 | audio | sink |
| `midi_capture`, `midi_capture_<n>` | midi | source |
| `midi_playback`, `midi_playback_<n>` | midi | sink |

You can reference hardware inline without an alias: `usb/1235:8210/capture_l`
or `pci/8086:a171/playback_1`.

#### Device presets (hardware synths)

A hardware synth in a rig needs its sound picked as much as a plugin does.
A Device names its presets, like an App; a rig picks one per device:

```yaml
kind: Device
metadata: {name: fm1}
spec:
  usb: "1209:0001"
  presets:
    glass: {program: 21}            # deviant: preset 22 (program changes count from 0)
    dark-glass: {program: 21, cc: {74: 40}}
  presetDelay: 1                    # seconds after it appears, before sending (default 1)
---
kind: Rig
spec:
  devices:
    - {device: fm1, preset: glass}
```

- **The same MIDI presets as Apps** (`channel`, `bank`, `program`, `cc`,
  `midi`; the shared model is `MidiPreset`). No `args`: there's no command.
- **Names on the Device, choice in the Rig.** The Device file is
  per-machine and knows the synth's numbering; a rig says `glass`, so it
  stays portable, the way Device aliases keep hardware IDs out of rigs.
- **Where it goes:** from r7s's own sequencer port to the device's first
  MIDI input (`midi_playback_1`), with no rig connection needed. r7s
  subscribes that port to the device's input first and leaves it: a kernel
  MIDI port opens its device only while something subscribes to it, and a
  direct event to it otherwise fails with "No such device" (found on the
  FM-1). Events are still addressed to that one input. Later ports (often a DIN thru) aren't sent to, so a
  preset never reaches a synth chained behind.
- **When:** once the device's MIDI input exists and has for `presetDelay`
  seconds, then once per appearance. Unplugging and plugging it back in
  (a new sequencer address, or a reappearance after absence) sends again,
  as does an apply that changes the rig's preset or the preset's messages.
  Nothing else does: tweaks made on the synth afterwards stand, as with
  Apps. Plugins don't restart for any of this.
- **Status:** `r7sctl describe rig` lists each device preset as Sent,
  Waiting (and why: not connected, no MIDI input, the delay) or Error; the
  log records `PresetLoaded` for `device/<name>`.
- **Validation:** tier 1 checks that the Device exists and names that
  preset, and that a rig lists each device once; tier 2 that the device is
  connected and has a MIDI input.

### PluginHost

How plugins are run. A PluginHost names a configured **driver** (the program
that loads plugins). Rigs refer to it by name, the way a pod refers to a
Kubernetes `RuntimeClass`, and the driver code implements one interface, the
way container runtimes implement the CRI.

```yaml
apiVersion: r7s/v1
kind: PluginHost
metadata:
  name: jalv
spec:
  driver: jalv                 # jalv | carla | mod-host
  jalv:                        # optional; settings for this driver only
    path: ~/.local/opt/r7s-jalv/bin/jalv
---
apiVersion: r7s/v1
kind: PluginHost
metadata:
  name: carla
spec:
  driver: carla
  display: auto                # auto | always | never; only for drivers with native UIs
  carla:
    process: perPlugin         # perPlugin (default: one Carla per plugin) | shared (one for all)
```

- **Machine-specific, like Device.** A Device hides hardware IDs behind an
  alias that rigs use. A PluginHost does the same for binaries, paths and
  process settings. A rig says `host: carla`, and each machine defines what
  `carla` means there. Keep PluginHosts in a per-machine file next to the
  Devices.
- **The driver block matches the driver.** `spec.<driver>` is optional, and
  setting a block for a different driver is an error. Several PluginHosts
  can share a driver, for example two jalv builds or a shared and a
  per-plugin Carla.
- **`display`** decides whether plugins on this host may open native
  windows. It sits on the host because whether a screen exists is a
  property of the machine and host, not of the rig: the same rig can run
  with windows on a laptop and headless on a Pi.
  - **`ui: true` on a plugin means "open its window when it starts".** It
    doesn't decide whether a plugin *may* have a window: any plugin on a
    host whose driver has windows, and whose `display` isn't `never`, can be
    opened later from the tray or `r7sctl window open` (see Desktop tray).
  - `auto` (default): windows open when a graphical session is reachable
    (`$WAYLAND_DISPLAY` or `$DISPLAY`). Otherwise plugins run headless and
    the host logs one `NoDisplay` event.
  - `always`: a graphical session is required. Without one the plugins
    still run headless, but the host reports a `NoDisplay` problem, so the
    rig shows `Degraded`.
  - `never`: always headless. `ui: true` is ignored without a warning, and
    windows can't be opened from the tray or CLI either. Use it on a
    headless box that shares rigs with a desktop.
  - It's a common field, not part of a driver block, so every driver with
    native UIs reads it the same way. Setting `always` on a host whose
    driver has no UIs (jalv, mod-host) is a validation error. `auto` and
    `never` are always accepted.
  - On drivers with windows, `ui` and `display` are applied live: r7s
    opens or closes the window and never restarts the plugin for it.
  - **Window state works like a knob** (see Drift policy): the YAML sets
    where it starts, and you change it live. r7s opens a window when the
    plugin starts with `ui: true`, or when an apply changes `ui` or
    `display` so that it should be open. A window you close (its × button,
    the tray, or `r7sctl window close`) stays closed, and r7s logs
    `WindowClosed`. Reopen it from the tray or with `r7sctl window open`.
- **Built-in default.** r7sd always has an implicit `PluginHost/jalv`
  (driver `jalv`, default settings), so a simple rig needs no PluginHost at
  all. Applying a PluginHost named `jalv` replaces the built-in one.
- **Which host a plugin uses**, first match wins:
  1. `host:` on the plugin
  2. `host:` on the Rig
  3. `defaultHost` in Config
  4. `jalv`
- **Leave `host:` out of rigs unless the rig needs it.** A rig without one
  follows the machine (`defaultHost`), so the same rig runs in jalv on a
  laptop and in mod-host on a Pi. Set it when the rig actually depends on a
  host, such as a VST3 plugin that only Carla can load.
- **Mixing hosts in one rig is normal.** Every host's plugins are JACK
  clients, so connections, CC mapping and the web UI work the same across
  hosts.

**Drivers.** Capabilities live in the driver code, not in YAML. Validation
checks each plugin against its host's driver.

| Driver | Process model | Formats | Native UI | Presets | Status |
|---|---|---|---|---|---|
| `jalv` | one process per plugin | LV2 | no (see Execution modes) | yes | implemented |
| `carla` | shared or per plugin (`process:`) | LV2, VST3 (CLAP needs a newer Carla than Ubuntu's 2.5.10) | yes | LV2: yes, as Carla programs; VST3: no | implemented |
| `mod-host` | one shared process | LV2 | no | to be decided | planned |

**Driver interface** (`r7s.backend`), the r7s equivalent of the CRI:

- `start(spec, params) -> Instance`, plus `problems()` and `info()` for
  status and `system-check`. An `Instance` can be its own process (jalv) or a
  slot inside a shared process (mod-host, shared Carla). The reconciler
  doesn't care which.
- `set_param`, `stop`, `alive`, `exit_code` and `output_tail` per instance,
  as today.
- **Capabilities:** the formats it loads, and whether it supports native UIs
  and presets.
- **JACK naming:** the driver reports each instance's JACK client and port
  names. jalv uses `r7s-<id>`. A driver that can't choose client names maps
  its own names to plugin ids, so endpoints in YAML never change with the
  host.

**Runtime model.**

- **One backend per PluginHost.** The reconciler keeps a map from host name
  to backend. Changing one PluginHost's spec restarts only the plugins on that
  host, except `display`, which drivers with windows apply live.
- **The host is part of a plugin's identity.** Moving a plugin to another
  host stops it on the old one and starts it on the new one. Other plugins
  keep running.
- **Shared-process crashes.** When a shared host process dies, all its
  instances fail together. The reconciler logs one `HostCrashed` event for
  the host (not one crash per plugin), relaunches the process with the
  usual backoff, then starts every plugin on it again with current spec
  values. Per-process hosts keep per-plugin backoff.
- **Process safety.** Every host process r7sd spawns, shared or not, starts
  under `setpriv --pdeathsig KILL` from the reconciler thread, as jalv does
  now.

### App

**Status: experimental.** Every program has its own habits (how it picks
MIDI inputs, whether it waits for its audio to be linked, how it saves,
which audio API it prefers), and the ones met so far (fm1-live, Helm) each
needed a new case. The schema may change; `validate` says so on every App.
Where an instrument also exists as an LV2 or VST3 plugin, the plugin is the
better choice.

A standalone program that makes sound (an emulator, a soft synth with its
own window) run as part of a rig. It isn't a plugin, so no PluginHost loads
it: r7s starts the program itself, supervises it, and wires its audio and
MIDI like a plugin's. Like Device and PluginHost, an App is
machine-specific (paths to binaries and firmware), and rigs refer to it by
name.

```yaml
apiVersion: r7s/v1
kind: App
metadata:
  name: fm1
spec:
  command: [~/.local/opt/fm1-emu/fm1-live, --fwsc, ~/src/deviant/app/build/deviant.fwsc,
            --midi, "{midi}", --flash, "{state}/flash.bin"]
  env: {}                       # optional, added to r7sd's environment
  audio:
    via: alsa                   # the program plays through ALSA (PipeWire's ALSA plugin)
    outputs: [output_FL, output_FR]
  midi:
    via: alsa                   # the program reads the ALSA sequencer; r7s gives it {midi}
  stopTimeout: 5                # seconds after closing its window, before SIGTERM
  presets:                      # optional: named sounds a rig can pick (below)
    vowels: {program: 8}                         # program change (0-based: slot 9)
    dark-vowels: {program: 8, cc: {74: 40}}      # then CCs, in order
    dx7: {args: [--syx, ~/banks/dx7.syx]}        # command-line flags
  presetDelay: 1                # seconds after it opens its MIDI input, before MIDI presets
---
# in a Rig
plugins:
  - {id: fm1, app: fm1, preset: vowels}   # ui: false starts it closed (open it from the tray)
connections:
  midi:  [{from: "keys:midi_capture", to: "fm1:midi_in"}]
  audio: [{from: "fm1:output_FL", to: "verb:input_1"}]
```

- **Command templates:** `{midi}` is the name of the sequencer port r7s
  made for this app, `{state}` a folder kept for it under r7s's state
  directory (`apps/<plugin id>`), `{client}` its JACK name (`r7s-<id>`).
  `~` is expanded in each argument.
- **Audio (`via: alsa`):** r7s starts the program with
  `PIPEWIRE_ALSA='{ node.name = "r7s-<id>" node.autoconnect = false … }'`,
  so its playback stream appears in JACK as `r7s-<id>:output_FL/FR` and
  PipeWire doesn't wire it to the speakers itself. `outputs` lists the
  ports; rigs use them as `<id>:<port>`. r7sd itself runs under pw-jack;
  apps are started without PipeWire's libjack on their library path, so
  programs that prefer JACK when they find a server (JUCE ones, like Helm)
  use ALSA as declared. Programs that are JACK clients (`via: jack`, named
  with `{client}`) and audio inputs come later. Programs that don't send any
  audio until their stream is linked (fm1-live, Helm) are fine: r7s links
  the outputs as soon as they appear.
- **MIDI (`via: alsa`):** many programs (fm1-live, anything built on
  midir/RtMidi) subscribe to sequencer sources once, at startup, and expose
  no port to connect to later. So r7sd creates one source port per app,
  `r7s-<id> midi`, before starting it, and passes its name as `{midi}`. When
  the program has subscribed, r7s finds its input port by following that
  subscription, and connects the rig's MIDI sources straight into it with
  ALSA third-party subscriptions (what `aconnect` does). It re-checks every
  pass, so a controller plugged in later, or a restarted program, is
  wired again. App MIDI comes from Devices; MIDI from a plugin's output
  into an app comes later.
  - **Programs that open every input themselves** (JUCE, e.g. Helm) don't
    take a `{midi}` port: at startup they subscribe to every source that
    exists, with input ports that refuse third-party subscriptions. r7s
    finds those by process (an ALSA sequencer client records its owner's
    pid). Presets are sent straight to that port, which needs no
    subscription. A rig connection whose source the program already
    listens to shows Connected (r7s doesn't link it again, which would
    double every note); one it isn't listening to can't be added, and shows
    Pending with "restart it once the device is plugged in".
- **Its window is the program.** For an app, "window open" means running:
  - `ui` (default true) means "start it with the rig"; `ui: false` keeps it
    closed until opened from the tray or `r7sctl window open`.
  - Closing its window ends the program. Exit code 0 after that is the user
    closing it: state `Closed`, no restart, no crash. Like a plugin window,
    it stays closed until reopened, an apply changes the App or `ui`, or
    r7sd restarts. A non-zero exit or a signal is a crash: restart with
    backoff.
  - The tray and `r7sctl window close` *hide* a running app's windows
    (withdrawn from the window manager) rather than quitting it: it keeps
    playing and keeps its state, and `window open` shows the same process
    again. Only a stopped app (closed by the user, or `ui: false`) is
    started by `window open`. Without X11 windows to hide, `window close`
    stops it instead.
  - r7s stops an app (rig change, `ui: false`, r7sd shutting down) the way
    a window manager closes it: a `WM_DELETE_WINDOW` message to its X11
    windows (found by `_NET_WM_PID`, or the X-Resource extension for
    programs that don't set it), then SIGTERM after
    `stopTimeout`, then SIGKILL. Programs that save state on exit
    (fm1-live writes its flash) keep it.
- **Rig status:** a `Closed` app doesn't make a rig Degraded; its
  connections show `Pending (app closed)`.
- **No `parameters:`.** An app is controlled by MIDI (and its own window);
  its saved state is whatever the program keeps in `{state}`.
- **Presets.** An App names its presets; a rig plugin picks one with
  `preset:`, which must be one of them. A preset is either or both of:
  - **MIDI** (`channel` 1–16, default 1; then `bank` 0–16383 as CC 0/32,
    `program` 0–127, `cc: {number: value}` in the order written, and `midi:`
    raw messages as hex, e.g. `"F0 7D 01 F7"`, for anything else). r7s sends
    them from its own port for the app (the one `{midi}` names, which the
    program already reads), so they don't need a MIDI Device. The App needs
    `midi:`.
  - **`args`**, added to the end of the command: for programs that load a
    sound from a file or flag. Changing them restarts the program.
  - **When MIDI is sent:** after each start or restart, `presetDelay`
    seconds (default 1) after the program opens its MIDI input. Programs
    boot after that point: deviant on fm1-live drops a program change sent
    at once and takes one 0.2 s later. An apply that changes the preset
    sends the new one live, without a restart. Showing a hidden window
    doesn't resend.
  - **Absolute messages, not knob turns.** Programs keep their own state
    (deviant reloads its last preset from flash), so "turn PRESETS +8"
    lands somewhere different each time; a program change doesn't.
  - **Sent once, not enforced:** like a plugin preset, it sets a starting
    sound; tweaks afterwards (from the app's window or a controller) stand
    until the next start or preset change.
  - Status shows the preset and whether it's been sent (`Pending` while the
    app boots or its MIDI input isn't open); events log `PresetLoaded`.
- **No PluginHost.** App plugins run on the built-in `app` runner; `host:` on
  them is an error, and a Rig's `host:` doesn't apply to them.

### Rig

The primary resource: a plugin graph plus its connections.

```yaml
apiVersion: r7s/v1
kind: Rig
metadata:
  name: guitar-rig
spec:
  # host: jalv                              # optional rig-wide PluginHost; usually left out
  plugins:
    - id: amp
      lv2: "http://guitarix.sourceforge.net/plugins/gx_amp#GUITARIX"
      parameters:
        DRIVE: 0.7                          # scalar shorthand
        BASS: { value: 0.5, cc: 11, channel: 1, device: midimix }
        TREBLE: { value: 0.4, cc: 12, device: midimix, min: 0.2, max: 0.8 }
        MODE: "Lead"                        # enumeration label (lv2:scalePoint)
    - id: verb
      lv2: "urn:zamaudio:ZamVerb"
      bundle: ./plugins/ZamVerb.lv2         # optional, relative to this file
      ui: false                             # true: open its window at start (hosts with windows)
    - id: cab
      vst3: "..."                           # placeholder ID
      host: carla                           # per-plugin PluginHost override
  connections:
    audio:
      - from: scarlett:capture_l
        to: amp:in
      - from: amp:out
        to: verb:lv2_audio_in_1
      - from: verb:lv2_audio_out_1
        to: scarlett:playback_l
    midi:
      - from: midimix:midi_capture
        to: amp:midi_in
```

- **Plugin format is tagged.** Each plugin sets exactly one of `lv2:`,
  `vst3:` or `clap:`. Whether a format runs depends on the plugin's host:
  validation rejects a format its driver can't load. Only jalv exists in v1,
  so in practice only `lv2:` runs until the Carla driver lands.
- **`host:`** picks a PluginHost by name, on a plugin or for the whole rig.
  See PluginHost for the full lookup order.
- **Full IDs only.** No aliases or fuzzy names. `r7sctl plugins scaffold`
  generates the stanza for you.
- **`bundle:`** adds one local LV2 bundle to discovery for this plugin, so a
  rig repo can ship its own plugins. It is resolved relative to the file that
  declares it.
- **`preset:`** restores an LV2 preset (by label or URI) when the plugin
  starts. Use it for state that isn't a simple control: drum kits, sample
  paths, IRs, JUCE plugin state. The workflow is to pick the settings once in
  the plugin's own window (`pw-jack jalv.gtk3 <uri>`), save a preset to
  `~/.lv2`, and reference it.
  - **Lookup:** `plugins inspect` lists presets. Labels match exactly, then
    case-insensitively; ambiguous labels must use the URI.
  - **Values:** the preset's control values become the parameter baseline,
    and values in `parameters` override them.
  - **Restart:** changing `preset:` restarts only that plugin.
  - **How it's loaded:**
    - A preset that *is* its own file (host-saved, e.g. jalv's) is passed to
      jalv as a file **path**, so its whole state is restored before audio
      starts.
    - A preset sharing a file (URI with `#fragment`) is applied with jalv's
      console `preset` command after launch, then r7s re-sends the YAML
      values.
  - **Why a path:** given a preset URI on its command line, jalv 1.8 restores
    an empty state (third_party/jalv/UPSTREAM.md).
- **Parameters** are addressed by LV2 port symbol and given in the plugin's
  own units. A value is a number, a bool (for toggled ports), or a scale-point
  label (for enumerations).
- **MIDI CC mapping** goes inline on the parameter: `cc` (0–127), `channel`
  (1–16, omitted = omni), `device` (Device alias), and optional `min`/`max`,
  which default to the port's range. `r7sd` does the mapping itself, since
  jalv has none. See "MIDI CC mapping" below.
- **Endpoints** are `<plugin-id | device-alias>:<port>` or an inline hardware
  reference. Plugin ids must not collide with device aliases. Ids are at
  most 48 characters, because the JACK client is `r7s-<id>` and JACK caps
  names at 63.
- **Port-level edges.** Each port of a stereo plugin is wired explicitly.

### ActiveRig

Selects which rig is live. It is a singleton (by convention named `current`).

```yaml
apiVersion: r7s/v1
kind: ActiveRig
metadata:
  name: current
spec:
  rig: guitar-rig
```

### Config

Also a singleton. `metadata` is optional and defaults to `name: default`.

```yaml
apiVersion: r7s/v1
kind: Config
spec:
  defaultHost: jalv      # PluginHost for plugins and rigs that don't set host:
  pluginPaths:
    - ~/.lv2
    - /usr/local/lib/lv2
    - /usr/lib/lv2
```

- **`defaultHost`** names a PluginHost, the built-in `jalv` included. It's
  the machine-level choice, so rigs can stay host-neutral.
- **Removed: `backend`.** It never chose anything at runtime (r7sd always
  ran jalv). Validation reports it as an error that points to `defaultHost`.
- **Moved: `display`.** It's now `PluginHost.spec.display`. In Config it
  only ever produced a warning. Validation reports it as an error that points
  to the PluginHost field.
- **Deprecated: `jalvPath`.** It still sets the path of the built-in `jalv`
  host, with a validation warning. It's ignored, with a warning, once a
  `PluginHost/jalv` is applied. Use `PluginHost.spec.jalv.path` instead.

**Plugin path precedence:**

1. `--plugin-path` flags.
2. A Config resource among the `-f` inputs.
3. `~/.config/r7s/config.yaml`.
4. `$LV2_PATH`.
5. Built-in defaults: `~/.lv2`, `/usr/local/lib/lv2`, `/usr/lib/lv2`, and
   the multiarch `/usr/lib/<triplet>/lv2`.

## Inputs

`-f` accepts the same things kubectl does:

- a file
- a multi-document stream (`---`)
- a directory (`-R` to recurse)
- `-` for stdin
- repeated `-f` flags

## Apply semantics

- `apply` creates or updates resources by `(kind, name)`. `delete` removes
  them. `--prune` (delete what isn't in the input) comes later.
- Every apply runs admission (both tiers) first. If anything fails, nothing
  is stored.
- **Incremental reconcile.** r7sd diffs the desired state against what it
  observes:
  - Unchanged plugins keep running without a gap.
  - Only changed jalv processes start or stop, and only changed connections
    are re-cabled.
  - A changed URI, bundle or host restarts that one plugin.
  - A changed PluginHost spec restarts only the plugins on that host.
    `display` is the exception: on drivers with windows it's applied live.
  - Parameter changes are sent live.

### Drift policy

- **Structure is reconciled continuously.** A crashed plugin gets restarted.
  An r7s-declared connection removed elsewhere (qpwgraph, etc.) is restored.
- **Parameters follow the spec, not the knob.** r7sd tracks the last value it
  sent each parameter. It sends a new one only when the desired value
  changes: an edit in the YAML, a parameter removed (back to the plugin
  default), or a rig switch. A live tweak from a native UI or MIDI CC
  therefore persists until the spec changes. A crashed plugin is relaunched
  with the current spec values.
  - `r7sctl diff -f` shows what an apply would change (exit 1 if anything).
  - `r7sctl snapshot RIG` prints the active rig with live values, to write
    back to YAML.

### MIDI CC mapping

- **Input path:** r7sd's own ALSA sequencer client (`r7sd:cc-in`) subscribes
  to each mapped device's MIDI inputs, alongside PipeWire. This deliberately
  isn't a JACK MIDI client: a Python callback in the realtime graph would
  turn any GC pause or GIL wait into an xrun for the whole rig. Off the
  graph, a stall only delays a knob.
- **Routes:** each pass, the reconciler rebuilds routes as (sequencer source,
  channel or omni, cc) → (plugin, symbol, scaling) from the active rig, and
  the router thread syncs its subscriptions to match. An unplugged or
  replugged controller drops out of or rejoins the route set on its own.
- **Scaling** maps 0–127 onto `min`..`max`, which default to the port's range:
  - linear by default
  - logarithmic for ports marked `logarithmic` with a positive range
  - integer ports round
  - toggles: ≥ 64 is on
  - enumerations step through the scale points inside the range
- **Floods are coalesced.** A batch of pending events sends only the latest
  value per parameter: a 128-message sweep became 2 `set`s in testing.
- **Semantics:** a CC sets the parameter's *live* value but not its
  *applied* value (see Drift policy), so later reconcile passes never revert
  it. A spec edit still wins, and `snapshot` captures the CC'd values.
- **Mappings don't filter MIDI connections.** A `midi:` connection from the
  same device still forwards every message, mapped CCs included. Map CC 7
  (channel volume) to a parameter while that controller also feeds a synth,
  and the synth's volume moves too. The end-to-end test hit exactly this.
  Pick CCs the synth ignores, or a channel it doesn't listen on. A per-edge
  filter could come later.

### Graph ownership

r7s manages only what it created: its plugin clients and the connections it
declared. It never removes connections it didn't create, even ones that touch
r7s ports or referenced devices. That makes it safe on a desktop where a DAW
or browser is also using the audio stack.

### Daemon and API

- **Process:** `r7sd` runs as a systemd user unit
  (`packaging/systemd/r7sd.service`). When PipeWire is running it re-execs
  itself under `pw-jack`, so it and every jalv child use PipeWire's libjack.
- **API:** JSON over HTTP on `$XDG_RUNTIME_DIR/r7s.sock` (mode 0600):

  | Method and path | Purpose |
  |---|---|
  | `GET /v1/status` | Daemon, JACK and plugin host health |
  | `GET /v1/events` | Recent events |
  | `GET /v1/resources[?kind=]` | List stored resources |
  | `GET /v1/resources/{Kind}/{name}` | One resource, with status |
  | `POST /v1/apply` | Admit and store (`{documents, dryRun}`) |
  | `POST /v1/diff` | What an apply would change |
  | `POST /v1/delete` | Delete (`{refs, dryRun}`) |
  | `GET /v1/snapshot/{rig}` | The active rig with live values |
  | `POST /v1/plugins/{id}/window` | Open or close a plugin's window (`{open: true\|false}`); live state only, nothing is stored |

  `/v1/status` reports each plugin's `window`: `open`, `closed`, or
  `unsupported` (its host has no windows, or `display: never`).

  The client sends each document with its source file and a line map, so
  server-side diagnostics still point at `file:line`. File-relative
  `bundle:`, `pluginPaths`, `jalvPath` and PluginHost driver paths (such as
  `spec.jalv.path`) are made absolute client-side.
- **Admission:** tier 1 runs with strict references against the store merged
  with the incoming resources, and tier 2 runs on the incoming resources.
  Hardware problems are warnings, not errors: like a pending pod, the rig
  waits for the device.
- **State:** `~/.local/state/r7s/resources/<Kind>/<name>.json`. Each apply that
  changes a resource's spec bumps its `generation`. Status reports the store
  revision the reconciler last finished, which is what `apply --wait` waits
  for.
- **Reconciler:** one thread owns all side effects. API calls and JACK
  callbacks only wake it, and it also runs every 2s.
  - Rig phases: `Ready`, `Progressing`, `Degraded` (crash loop, unresolved
    edge, missing plugin), and `Inactive`.
  - Crashed plugins restart with exponential backoff (1s doubling to 30s).
- **Process safety:** plugin host processes (jalv children today) start
  under `setpriv --pdeathsig KILL`, so they die with r7sd even on SIGKILL. The signal is tied to the spawning
  *thread*, so only the reconciler thread spawns and stops plugins.

## Validation (admission)

### Tier 1: offline/structural (runs anywhere)

- YAML syntax, envelope, and schema, including unknown fields (`extra:
  forbid`) and value ranges such as CC 0–127.
- Exactly one plugin format per entry.
- Each plugin's host resolves: `host:` on plugins and rigs, and
  `defaultHost` in Config, name an applied PluginHost or the built-in
  `jalv`. Deleting a PluginHost a rig still uses is refused.
- The host's driver supports what the plugin asks for: its format, `ui:
  true`, and `preset:`. An unsupported format is an error. `ui: true` on a
  host without UIs is a warning (the plugin runs headless).
- A PluginHost's driver block matches its `driver`, and `display: always`
  is only set on a driver with native UIs.
- Plugin ids are unique within a rig and don't collide with device aliases.
- Endpoint syntax.
- Device port names are canonical, used in the right direction (capture
  only in `from`, playback only in `to`), and listed under the matching
  connection type (audio vs. midi).
- `from` ≠ `to`, and no duplicate edges.
- Graph cycle detection on plugin nodes. Device capture and playback are
  separate nodes, so a device → … → same device chain is not a cycle.
- References (device aliases, ActiveRig → Rig, `device:` on CC maps) resolve
  within the input set. In offline mode an unresolved reference is a warning
  (the daemon's store may define it). At apply time it is an error.

### Tier 2: environmental (`--live`; always run on apply)

- **Plugin checks**, from TTL metadata in the configured plugin paths:
  - The plugin URI is installed.
  - Endpoint ports exist, with the right direction and type (audio/midi).
  - Parameters name control input ports, and values are in range (or a valid
    scale-point label).
  - CC maps target control inputs.
- **Host checks:** each PluginHost a rig uses reports its driver's
  `problems()` (binary missing, version too old) as warnings, the same ones
  `system-check` shows.
- **Hardware checks**, from PipeWire, sysfs and the ALSA sequencer. These are
  always warnings, never errors, because the rig waits for the hardware.
  They cover Devices in the input, plus stored Devices an incoming Rig uses,
  and only the sides some rig actually uses (audio capture or playback, MIDI
  in or out, or MIDI in for a CC mapping). They warn about:
  - a device that isn't connected
  - an ambiguous endpoint
  - a device with no MIDI inputs used for CC

```bash
r7sctl validate -f rig.yaml          # tier 1 only, runs anywhere
r7sctl validate --live -f rig.yaml   # tier 1 + tier 2
r7sctl apply -f rig.yaml             # validate both tiers, then reconcile
```

Diagnostics carry a severity (`error`/`warning`), the resource
(`Rig/guitar-rig`), a field path (`spec.connections.audio[2].to`), and a
message. `-o json` prints them as machine-readable output.

## LV2 metadata

r7s parses the bundles' TTL files itself with rdflib, in pure Python, so
`pip install` works on any architecture. The lilv Python bindings are an
optional fast path when installed.

- Bundles: `<path>/*.lv2/manifest.ttl` plus the files it links with
  `rdfs:seeAlso`.
- Per plugin: URI, name, class (category), binary, whether it has a native
  UI, and ports. Each port has index, symbol, name, direction, type
  (`audio | control | cv | midi | atom`), default/min/max, unit, properties
  (toggled, integer, enumeration, optional), and scale points.
- Parsed bundles are cached in `~/.cache/r7s/lv2/`, keyed by bundle path and
  TTL mtimes.

## CLI

```bash
# Plugin discovery (phase 1)
r7sctl plugins list [--category Reverb]
r7sctl plugins search reverb [--category ...]
r7sctl plugins inspect <uri>
r7sctl plugins scaffold <uri> [--id verb]   # YAML stanza, ranges as comments

# Validation (phase 1)
r7sctl validate [--live] -f <file|dir|-> [-R]

# Daemon operations (phase 2)
r7sctl apply -f ... [--dry-run] [--wait]
r7sctl get [rigs|devices|hosts|activerig|config|all] [NAME] [-o yaml|json]
r7sctl describe rig NAME | device NAME | host NAME   # live status + events
r7sctl diff -f ...                          # exit 1 if apply would change things
r7sctl delete KIND NAME | -f ...            # refused if it would dangle a reference
r7sctl snapshot RIG                         # active rig with live parameter values
r7sctl status                               # daemon, JACK, plugin host health

# Hardware discovery (phases 2–3)
r7sctl audio ports [-o yaml]                # yaml: ready-to-apply Devices
r7sctl midi devices [-o yaml]               # yaml: ready-to-apply Devices
r7sctl midi listen TARGET [--as alias]      # TARGET: usb/…, alsa/ID, card id, CLIENT:PORT
r7sctl midi sniff --timeout 30s             # summary of every CC you touched

# Observability (phase 4)
r7sctl logs [-f] [--since ...] [-u plugin/amp] [-p err] [-t xrun] [-o json]
r7sctl system-check [-o json]

# Plugin windows (with the Carla driver)
r7sctl window list                          # every plugin: open / closed / unsupported
r7sctl window open|close PLUGIN             # live only; the YAML is unchanged
r7sctl tray                                 # the desktop tray (see Desktop tray)
```

Every discovery and diagnostic command supports `-o json`.

## Execution modes

- **v1 is headless-only:** one console jalv process per plugin, no plugin
  windows. `ui: true` on a jalv-hosted plugin is accepted but only produces
  a validation warning; r7s never asks jalv for a UI. On jalv, `ui` isn't
  part of an instance's identity, so toggling it never restarts a plugin.
- **Native windows come with the Carla driver (v2).** Carla hosts every UI
  type and stays remotely controllable. Any plugin on a Carla PluginHost
  whose `display` allows it can have a window: opened at start with
  `ui: true`, or later from the tray or `r7sctl window open`.
  mod-host, also v2, is the single-process headless alternative for small
  devices.
- **Carla spike result (2026-12-04).** Tested with the distro package
  (Ubuntu 26.04, Carla 2.5.10) under PipeWire. As with jalv, every result was
  verified by measuring audio with a JACK client (a sine through ZamVerb at
  wet/dry 0, level read back after the plugin settles).
  - **No custom build.** Unlike jalv, r7s doesn't drive a Carla frontend.
    The package ships Carla's engine as a library
    (`/usr/lib/carla/libcarla_standalone2.so`) and Carla's own Python
    bindings (`/usr/share/carla/carla_backend.py`, standard-library `ctypes`
    only, no Qt). The driver is an r7s helper process that loads the library
    and takes line commands on stdin, the same contract as jalv. A bug would
    be in our helper, not something to patch in Carla.
  - **A dead bridge is a crashed plugin.** When a bridged plugin's process
    (a Windows bridge under Wine, say) dies, the helper lives on, and Carla
    reports no error: it deactivates the plugin and closes its window, and
    the JACK client stays, silent. r7s never deactivates a plugin, so the
    helper checks each plugin's `PARAMETER_ACTIVE` while idle (every 0.5 s,
    and at once when a window closes) and sends
    `{"event": "died", "id", "message"}`. r7sd then treats that plugin as
    crashed (a `Crashed` event with the reason, the usual backoff), and
    before restarting it removes the dead plugin from the helper, or ends
    a helper of its own, which frees its JACK client name. Other plugins in
    a shared helper keep running.
  - **No network: OSC is off.** Carla's engine starts an OSC
    remote-control server by default, on TCP and UDP ports from 22752 on,
    bound to every interface: anyone on the network could reach it. r7s
    drives Carla through the helper's stdin and stdout, and Carla's bridges
    talk over shared memory, so nothing needs it. The helper turns it off
    (`ENGINE_OPTION_OSC_ENABLED` 0, both ports -1) before starting either
    engine, the JACK one and the probe's Dummy one. That also matters for
    Wine: processes Carla starts (a bridge, and through the launcher
    `wineserver` and `explorer.exe`) inherited the open sockets and kept
    them after the helper exited. r7sd's own listener is the web UI, on
    127.0.0.1 unless `Config` says otherwise.
  - **One JACK client per plugin, even in a shared process.** In Carla's
    multiple-clients engine mode, each plugin registers its own JACK client
    under the name r7s gives it (`r7s-<id>`). No extra engine client
    appears. So `process: shared` means one helper per host and
    `perPlugin` means one helper per plugin, and JACK looks the same either
    way.
  - **Live parameters work:** master 0, -10, -20 and +6 dB measured -23,
    -33, -43 and -17 dB (the sine is -23 dB). A change takes a moment to
    settle, because the plugin smooths it.
  - **Windows work and stay controllable,** which jalv couldn't do.
    `show_custom_ui` opened a real ZamVerb X11 window. Parameter changes
    stayed exact while it was open. Closing it with the window manager's
    close button fired a `UI_STATE_CHANGED` callback (value 0); parameters
    kept working, and the window could be reopened. Hence the "a window you
    close stays closed" rule above: r7s learns of the close and respects it.
  - **Stopping is clean:** removing the plugins and closing the engine took
    under 0.1s, with or without a window open. Windows and JACK clients were
    gone afterwards.
  - **Port names differ from jalv.** Carla names JACK ports by the LV2 port
    *name* (`Input L`), not the *symbol* (`in_l`) that rigs use, and adds
    `events-in`/`events-out` ports. The driver maps symbols to names from
    the TTL metadata r7s already parses, so endpoints in YAML don't depend
    on the host. Validation must reject a plugin whose port names collide.
  - **Presets are Carla programs.** Carla lists a plugin's LV2 presets as
    programs, and loading one restored its values. The driver picks the
    program whose label matches the preset r7s resolved (by label or URI).
  - **A shared process dies as a unit.** SIGKILL of the helper removed
    every plugin's JACK client at once, which is the `HostCrashed` case in
    the runtime model.
  - **Threading:** every Carla call happens on the helper's main thread,
    which also runs `engine_idle()` about every 30ms. Window events and
    callbacks depend on that idle loop. A reader thread only queues stdin
    commands.
  - **Not yet tested:** VST3 plugins, GTK-based plugin windows, a single
    plugin crashing inside a shared process, and Wayland sessions.
- **jalv spike result (2026-11-15).** r7sd drives the console `jalv` over
  stdin: `set SYMBOL VALUE` for live changes, `-c SYM=VAL` for launch values,
  and `quit` to stop. Findings, all verified by measuring the audio output
  with a JACK client:
  - Distro jalv 1.8.0 ignores `set` on port controls, because port controls
    never get a value type. Fixed upstream in 1.8.2 (commit `1e63ed5`), but
    1.8.2+ needs lilv ≥ 0.28, which Ubuntu 26.04 doesn't ship.
  - Its console spins at 100% CPU once stdin closes and then ignores SIGTERM.
    A command line over 1023 bytes overflows a stack buffer and aborts.
    Both bugs are still on upstream main.
  - `jalv.gtk3` doesn't read stdin at all, so it can't be the controlled
    process.
  - **Decision:** r7s uses a patched 1.8.0 built by
    `third_party/jalv/build.sh` (patches in `third_party/jalv/patches/`),
    installed to `~/.local/opt/r7s-jalv`. r7sd still never closes a jalv's
    stdin on purpose, and it falls back to SIGKILL on its own child if
    `quit` times out.
  - **Native UIs: tested, not viable with jalv (2026-11-15).**
    - **No control:** with `-s`, console jalv shows a window only for UIs
      declaring `ui:showInterface` (ZAM/DPF yes; LSP's 195 plugins and x42
      no). While a window is open, it **stops reading stdin**:
      `run_custom_ui()` replaces the command loop. So no live parameters, no
      CC mapping and no `quit`. Verified: `set wetdry 10` left ZamVerb's
      knob at 50.
    - **Can't close or stop it:** closing the window through the window
      manager didn't end the UI loop, and SIGTERM then segfaulted (rc -11).
    - **No GTK route:** the GTK frontend has no stdin commands even in 1.10.
    - **Decision:** defer native windows to the Carla driver rather than
      fork jalv's GTK frontend.

## Observability

### Events

Every event has a type, a CamelCase reason (like a Kubernetes event), an
object (`plugin/amp`, `device/scarlett`, `connection/amp:out->verb:in`,
`rig/NAME`, `host/NAME`, `r7sd`, `jack`), a message, a syslog priority,
the rig active at the time, and optional fields.

| Type | Reasons |
|---|---|
| `xrun` | `Xrun`: delay (µs), DSP load, burst count. Xruns within 1.5s of r7s starting or stopping a plugin or re-cabling are marked "during a graph change", because PipeWire reconfiguring its graph often costs a cycle and isn't a sign of overload. |
| `plugin` | `Started`, `Stopped`, `Crashed`, `StartFailed`, `ParameterSet` (debug), `ParameterFailed`, `WindowOpened`, `WindowClosed` (by r7s or by the user) |
| `connection` | `Connected`, `Restored`, `Disconnected`, `ConnectFailed`, `DisconnectFailed` |
| `device` | `DeviceConnected`, `DeviceDisconnected` (Device presence, audio or MIDI), `SampleRateChanged` |
| `midi` | `CcUnmapped` (a mapping can't be routed), `CcValue` (opt-in: `Config.spec.log.midiCC: true`, debug) |
| `host` | `HostStarted`, `NoDisplay` (windows were requested but no graphical session is reachable), `HostCrashed` (a shared host process died, taking its plugins with it), `HostProblem` (a driver's `problems()`; replaces `system`/`BackendProblem`), `HostChanged` (spec changed; its plugins restart) |
| `reconciler` | `Applied` (with generation and source file), `Deleted`, `ApplyRejected`, `Error` |
| `system` | `Started`, `Stopping`, `Stopped`, `RigActivated`, `RigDeactivated`, `JackLost`, `JackConnected`, `LogBackendChanged` |

Priorities:

- **err:** crashes and failed operations.
- **warning:** xruns, unmapped CCs, device loss, rejected applies.
- **notice:** applies, deletes, rig switches, device arrival, sample-rate
  changes, daemon start and stop.
- **debug:** parameter sets and CC values.
- **info:** everything else.

Not logged: port registration (too noisy) and Program Change (arrives with
v2 banks).

### Backends

`Config.spec.log.backend: auto | journal | file` can be switched live.

- **Journal:** `auto` uses the journal whenever `/run/systemd/journal/socket`
  is writable. Events go to journald's native datagram protocol (no
  libsystemd binding) as `SYSLOG_IDENTIFIER=r7sd` with `R7S_TYPE`,
  `R7S_REASON`, `R7S_OBJECT`, `R7S_RIG`, `R7S_TEXT` and `R7S_<FIELD>`.
  Messages with newlines use the binary-safe encoding. `journalctl --user`
  reads them back with no group membership, from a user service or a
  terminal.
- **File:** `~/.local/state/r7s/events.jsonl` (one JSON object per line,
  rotated at 10 MB, 3 backups) when there's no journal (minimal Pi images,
  containers) or when `file` is chosen.
- **stderr:** events are echoed to stderr for terminal runs. The echo is
  skipped when stderr *is* the journal (`JOURNAL_STREAM`), so events don't
  appear twice under systemd.

### `r7sctl logs`

```bash
r7sctl logs                          # last 50 events
r7sctl logs -f -n 0                  # only new events
r7sctl logs --since "5 minutes ago"  # or today, 14:30, "2026-11-15 14:30", @epoch
r7sctl logs -u plugin                # every plugin; -u plugin/amp, -u connection, -u device/x
r7sctl logs -p err                   # err and more severe
r7sctl logs -t xrun --rig guitar-rig
r7sctl logs -o json                  # JSON lines, same shape as events.jsonl
```

- **Choosing a backend:** `logs` asks the running daemon which backend it
  writes to. If the daemon is down, it uses the journal when available,
  else the file.
- **Filtering:** the same filters run in Python on both backends, and on the
  journal they're also passed through as `journalctl` matches. Results
  match either way.
- **Follow:** `--follow` on the file backend survives rotation.

### `r7sctl system-check`

One line per check, ✓/!/✗/·, with a fix hint. Exit 1 on any failure.

| Check | What it verifies |
|---|---|
| PipeWire | the socket and version |
| pipewire-jack | `pw-jack` is installed |
| pw-dump | the hardware inventory works |
| JACK | a real client connects: sample rate, buffer and latency, DSP load |
| plugin hosts | each PluginHost's driver `problems()`; for jalv: found, ≥ 1.8.2 or the patched build (distro 1.8.0 fails) |
| plugin formats | which kinds of plugin this machine can run (below) |
| ALSA sequencer | reachable; ports on cards |
| sound cards | listed from sysfs |
| realtime | `RLIMIT_RTPRIO` or rtkit |
| CPU governor | `performance` recommended |
| event log | what the running daemon actually writes to |
| r7sd | version, active rig and its phase, xrun count |
| systemd unit | installed and enabled |

#### Plugin formats

The component checks say what's installed; these lines answer the
question a user actually has: "can I run this kind of plugin here?" One
line per kind, from the same facts plus the CPU:

| Line | Runnable when | Counts |
|---|---|---|
| LV2 | jalv works, or Carla is installed (names the hosts that can run it) | LV2 plugins found |
| VST3 (Linux) | Carla is installed | bundles with a build for this CPU (`Contents/<cpu>-linux`), and those without one |
| VST2 (Linux) | Carla is installed | `.so` files for this CPU, and those for another CPU or 32-bit (ELF header) |
| Windows 64-bit | an x86-64 CPU, Wine, `carla-bridge-win64.exe` and `jackbridge-wine64.dll` | 64-bit `.dll`/`.vst3` in the Wine prefix |
| Windows 32-bit | the same with the 32-bit bridge files, plus Wine's 32-bit loader | 32-bit ones |
| CLAP | never yet: Carla 2.5.10 has no CLAP | none |

- **Status.** ✓ when it can run. When it can't: ! if plugins of that kind
  are installed (they won't load), else · (nothing lost). Never ✗: a
  missing optional format isn't a broken install; a rig that needs one
  fails validation and its host check, which say so.
- **The CPU decides first.** Carla's Wine bridges are x86 Windows programs
  run by Wine, which on an ARM board like a Raspberry Pi can't run them.
  There the Windows lines say "not on aarch64" (·, with no install hint;
  the Wine prefix isn't searched), and
  the Wine and bridge component checks collapse into that one line instead
  of suggesting `apt install wine`. Linux plugins built only for another
  CPU are counted, because they're the usual surprise on a Pi (most
  commercial Linux VST3s ship `x86_64-linux` only).
- **The hint is the first missing piece's** (jalv's build, Carla's package,
  Wine, a bridge package), the same text the component check gives.
- **JSON:** the same `Check` objects, named `LV2`, `VST3`, `VST2`, `Windows
  64-bit`, `Windows 32-bit` and `CLAP`, after the component checks.
- **Built from facts, not from probing plugins:** listing folders and
  reading file headers only, so it stays fast with hundreds of plugins. A
  pure function from those facts to lines is what the tests exercise, with
  an x86-64 laptop and a Pi as cases.

## Web UI (phase 5)

A read-only view of the rig, served by r7sd. No build step, no
dependencies, and nothing loaded from the internet, so it works on an
offline Pi at a gig.

### Serving and security

- **Listener:** `Config.spec.ui.listen`, default `127.0.0.1:7377`. Use
  `0.0.0.0:7377` (or `[::]:7377`) to expose it on the LAN deliberately;
  without that, view a headless Pi with `ssh -L 7377:localhost:7377 pi`.
  `ui.enabled: false` turns it off. Changes apply live.
- **Finding it:** `r7sctl ui [--open]` prints or opens the URL, and
  `r7sctl status` shows it.
- **Read-only:** the listener has only GET routes (the page, `/api/graph`,
  `/api/status`, `/api/events`, `/api/stream`). Anything else returns 405.
  apply and delete stay on the Unix socket.
- **DNS rebinding:** on loopback, requests whose `Host` isn't
  localhost/127.0.0.1/::1 get 421. Otherwise a hostile page could resolve
  its own name to 127.0.0.1 and read the rig through your browser.
- **Content-Security-Policy:** `default-src 'self'`, no inline script.
  All data enters the DOM through `textContent`, never `innerHTML`.

### Graph

- **Model:** `/api/graph?rig=` returns nodes for plugins and device
  *sides*. A device used for input and output appears twice: "(in)" on the
  left, "(out)" on the right, so the graph always reads left to right.
  Edges are port-level, with live state (Connected, Pending, Unresolved
  with a reason, Inactive). Each plugin carries its parameters with live
  value, spec value, applied value, drift, and CC mapping.
- **Layout:** `layout.js`, about 200 lines, unit-tested with Node.
  - **Columns:** hardware inputs, then plugins by longest path (source
    plugins like oscillators start in the first plugin column), then
    hardware outputs.
  - **Ordering:** barycenter sweeps within each column to reduce crossings.
  - **Long edges:** an edge skipping columns gets a dummy node per column,
    so it runs in its own lane instead of through other nodes.
  - **Robustness:** cycles and dangling edges are tolerated.
- **Plugin view:** one box per plugin. Parallel cables collapse into a
  bundle labelled "N cables". Single cables between neighbours aren't
  labelled (they'd collide with nodes); their ports are in the tooltip and
  the port view.
- **Port view** (`?view=port`): ports listed per node, cables attached to
  port rows.
- **Status at a glance:**
  - stripe colour per plugin state: Running, Starting/Waiting, CrashLoop,
    Inactive
  - chips: restarts ↻N, drift ≈N, CC, missing plugin, absent device
  - absent devices drawn dashed
  - Pending cables animated; Unresolved red and dotted
- **Details panel:** click a node, or deep-link with `#p:drive`. Shows
  state, PID, uptime, restarts, last error and output, ports, a parameter
  table (live vs spec, drift highlighted, CC badges, ranges and labels),
  and the node's connections with reasons.
- **Other rigs:** the rig picker shows stored, inactive rigs statically
  (`?rig=NAME`). Problem banners are scoped to the active rig.
- **Live updates:** SSE `/api/stream` sends each event plus a status ping
  per reconcile pass. The page re-fetches the graph at most every ~0.7s.
  EventSource reconnects on its own, and the header dot shows the
  connection state.
- **Interaction and layout:**
  - wheel zoom, drag pan, pinch zoom
  - fit-to-screen never shrinks below 70% (45% on phones); past that you
    pan instead of squinting
  - a ResizeObserver keeps the zoom level stable when the panel opens or
    the window resizes
  - the event footer has a fixed height, so arriving events don't rescale
    the graph
  - phones get a normal scrolling page
  - light and dark follow the system setting

## Desktop tray

A small tray icon for desktop sessions: it lists the active rig's plugins
and apps, and opens or closes their windows (for an app, hides or shows
it while it runs, or starts it if it isn't running; see App). It's a client of the r7sd API, like
`r7sctl` and the web UI, and it changes only live window state, never the
YAML.

```
 [r7s icon: green Ready, yellow Progressing, red Degraded]
 ├─ Rig: beatstep-303 (Ready)
 ├─ ───────────────
 ├─ ☑ synth                      ← window open; click to close
 ├─ ☐ verb                       ← click to open
 ├─   amp  (headless: jalv)      ← greyed out: its host has no windows
 ├─ ☐ fm1  (app)                 ← an app: click to show it (or start it)
 ├─ ───────────────
 ├─ Open web UI
 └─ Quit tray
```

- **Why a tray:** once you close a plugin's window, you need a way back to
  it that doesn't mean editing YAML twice or restarting the plugin (which
  cuts its audio). `r7sctl window open` does the same from a terminal.
- **Toolkit:** Qt's `QSystemTrayIcon`, via the system's PyQt5. It speaks the
  D-Bus StatusNotifierItem protocol (KDE, GNOME with Ubuntu's AppIndicator
  extension) and falls back to the X11 tray protocol (i3bar, XFCE).
- **Why the system's PyQt5:** windows only exist on Carla hosts, and the
  distro Carla package already depends on `python3-pyqt5`. So any machine
  where the tray is useful already has Qt, and r7s doesn't need a 60–200 MB
  pip dependency.
- **Running it:** `r7sctl tray` runs the tray under `/usr/bin/python3`,
  because r7s's own virtualenv can't see system packages. The tray module
  imports only the standard library, PyQt5 and r7s's API client, so the
  client must not import the daemon or anything with third-party
  dependencies.
- **Starting it with the session:** `exec --no-startup-id r7sctl tray` in
  an i3 config, or an XDG autostart entry
  (`~/.config/autostart/r7s-tray.desktop`) on other desktops.
- **Staying current:** it refreshes from `/v1/status` every second or two.
  The Carla helper reports windows closed with their × button, so the
  checkmarks stay accurate. If r7sd isn't running, the icon shows that and
  the menu says so.
- **Not in the tray:** anything that changes the rig (switching rigs,
  parameters). Those stay in YAML; the tray is for windows and a glance at
  health.

## Hotplug

- **Source:** r7sd listens to kernel uevents on a netlink socket
  (`NETLINK_KOBJECT_UEVENT`, no libudev). `add`/`remove` of a `sound` card
  node triggers a hardware re-read immediately, then again at +0.5s, +2s
  and +5s. The kernel announces a card before udev has fixed permissions
  and before PipeWire has created its nodes, so the first read often
  misses it.
- **Effect:** device presence changes become `DeviceConnected` and
  `DeviceDisconnected` events, and edges and CC routes recover by
  themselves.
- **Without netlink** (containers): r7sd falls back to the existing
  triggers, which are JACK graph changes and a 10s periodic re-read.

## Distribution

- `pip install r7sctl` (Python ≥ 3.11).
- System deps: `pipewire-jack` (or `jackd`) and a jalv with working console
  `set` (≥ 1.8.2, or the patched build in `third_party/jalv/`). `mod-host` and
  `lilv-utils` are optional.
- **Carla is optional,** needed only for a `driver: carla` PluginHost. The
  distro packages are enough; r7s doesn't need its own build:

  ```bash
  sudo apt install carla python3-pyqt5   # Carla's engine and the system Qt for the tray
  ```

  Ubuntu 26.04 ships Carla 2.5.10. `python3-pyqt5` is already a dependency
  of `carla`; it's listed so the tray's requirement is explicit. Both pull
  in Qt5, so headless machines without a Carla host shouldn't need them.
  The README's install section has these instructions. `system-check`
  reports both, and fails if a Carla PluginHost is in use without Carla.
- Architecture-agnostic: x86_64, ARM64, ARM32, anywhere Linux + JACK runs.

## AI-assisted authoring

1. The AI runs `r7sctl plugins list -o json`, `r7sctl audio ports -o json`
   and `r7sctl midi devices -o json`.
2. The user describes the rig in natural language.
3. The AI resolves device IDs and plugin URIs from that live system state.
4. The AI runs `r7sctl plugins scaffold` to get parameter defaults and port
   names.
5. The AI generates the YAML. The user reviews it, then runs `validate`, then
   `apply`.

## Build phases

1. Schema, tier-1 validation, tier-2 plugin checks, TTL discovery, and the
   `plugins` and `validate` commands.
2. r7sd API and state store, jalv backend, device port resolution,
   incremental reconciler, and `apply`/`get`/`describe`/`diff`/`delete`/`snapshot`.
3. Tier-2 hardware checks, MIDI hardware resolution, CC mapping, and
   `midi devices`/`listen`/`sniff`.
4. Structured logs (journal/JSON), xrun events, `logs`, and `system-check`.
5. Web UI, then hotplug handling.

## VST3 metadata

LV2 bundles describe their ports and parameters in Turtle files r7s reads
directly. VST3 plugins describe themselves only through their own code, so
r7s asks Carla (`r7s.vst3`):

- **Probing.** The Carla helper's `--probe PATH` mode loads one plugin in
  Carla's Dummy engine (no JACK needed, so `validate` works anywhere Carla
  is installed) and prints its audio and MIDI port counts, whether it has a
  window, and its writable input parameters. A probe takes 1–2 s.
- **Caching.** Results are cached in `~/.cache/r7s/vst3`, keyed by the
  bundle's path and stamped with every file's mtime and size, so an upgrade
  reprobes. VST3s are probed when a rig or command names one, not scanned
  up front.
- **One model.** A probe becomes the same `Plugin` model LV2 uses
  (`format: vst3`, uri = the bundle's path), so validation, parameters,
  CC mappings, port names and the reconciler need no VST3 cases.
- **Naming in rigs.** `vst3: ZamVerb` is a bundle name in the VST3 paths
  (`$VST3_PATH`, else `~/.vst3`, `/usr/local/lib/vst3`, `/usr/lib/vst3`);
  an absolute or `~` path also works. Relative paths are refused because a
  stored rig no longer has a directory to be relative to.
- **Parameter symbols.** VST3 parameters have names but no symbols. Both
  the probe and the helper derive them with one function
  (`carla_host.param_symbols`): lowercased, non-alphanumerics to `_`,
  repeats suffixed `_2`, `_3`. Deriving them in the helper too means r7sd
  never sends Carla parameter indexes, which a plugin upgrade could shift.
- **Values.** Carla 2.5 exposes VST3 parameters normalized to 0..1, so
  rigs use 0..1. The plugin's unit goes in the parameter's display name,
  not on the range, because it describes the plugin's display value.
- **Ports.** Carla names a VST3's JACK ports `input_N`/`output_N` and one
  `events-in`/`events-out`; r7s uses those as symbols, except MIDI, which is
  `midi_in`/`midi_out` like most LV2 plugins.
- **Presets.** See VST3 presets below.
- **Not yet:** values in the plugin's units (Carla's parameter text).
  Windows plugins: see Windows plugins (Wine).

Verified on 2026-12-04 with the distro's ZamVerb.vst3 and Vital.vst3: live
parameter changes (`master_level` 0.25/0.5/0.75 gave -15/0/+15 dB, ZamVerb's
-30..+30 dB range), MIDI into Vital, windows, a cable to a jalv plugin, and
a shared-helper crash restarting both VST3s.

## VST3 presets

A VST3's sound is mostly state, not parameters (Vital's wavetables and
modulation). r7s keeps it in standard `.vstpreset` files (`r7s.vstpreset`):

- **Format.** The VST3 SDK's PresetFile: a `VST3` header with the
  processor's class ID, a `Comp` chunk (component state) and an optional
  `Cont` chunk (controller state), and a chunk list. Files are written in
  that layout so other hosts open them; files from other hosts load if
  their class ID matches.
- **Carla's form.** Carla 2.5 hosts VST3 through JUCE: `get_chunk_data`
  returns JUCE's `copyXmlToBinary` (`VC2!`, size, XML) with
  `<IComponent>`/`<IEditController>` in JUCE's MemoryBlock base64.
  `r7s.vstpreset` converts both ways; the helper loads a preset with
  `set_chunk_data` before the rig's parameters, and returns state for the
  `getState` op.
- **Class ID.** Carla doesn't report it, so the probe reads it from the
  plugin's factory (`GetPluginFactory`, first `Audio Module Class`) with
  ctypes, and validation compares it with the preset's.
- **Where.** Names resolve in `~/.vst3/presets/<Vendor>/<Plugin>/`, then
  `/usr/local/share/vst3/presets` and `/usr/share/vst3/presets` (the SDK's
  Linux locations); absolute/`~` paths also work.
- **Saving.** `r7sctl preset save PLUGIN NAME` → `POST
  /v1/plugins/{id}/preset`; the reconciler thread fetches the state, and
  r7sd (running as the user) writes the file. A save never changes the rig.
- **Parameters with a preset.** The preset's parameter values live inside
  opaque state, so r7s sends only the rig's explicit values and never
  resets others to defaults.

Verified on 2026-12-04 with Vital: a rig's `volume: 0.3` saved and then
loaded through `preset:` without `volume` played at the same level
(-43.7 dB, against -16.8 dB at the default), and a patch picked in Vital's
browser (THUNK, an 851 KB state) came back after a restart.

## Windows plugins (Wine)

**Status: experimental.** Windows-only plugins (much of the best free
software is Windows-only) run on Carla hosts through Carla's own Wine
bridge. It works well for the one plugin tried so far, but every plugin
exercises Wine differently.

- **How it runs.** Carla starts each Windows plugin in its own
  `carla-bridge-win64.exe` process under Wine. The bridge talks to the
  Carla helper over shared memory; the plugin's ports appear under the
  helper's JACK client exactly like a native plugin's (`<id>:input_1`), and
  its parameters, MIDI, state and window go through the bridge. Nothing
  outside the Carla driver needs a Windows case.
- **Needs:** Wine (64-bit; the 32-bit part runs most installers), Carla's
  `carla-bridge-win64.exe` (in Ubuntu's `carla` package) and
  `jackbridge-wine64.dll` (`carla-bridge-wine64`). On Ubuntu 26.04 that
  package collides with files `carla-lv2` already has; it installs with
  `dpkg -i --force-overwrite`. `r7sctl system-check` checks all three and
  says how to fix each.
- **Naming in rigs.** The same `vst3:` key. Names are looked up in the
  Linux VST3 paths, then the Wine prefix's VST3 folder
  (`$WINEPREFIX`, else `~/.wine`, + `drive_c/Program Files/Common
  Files/VST3`); a Linux plugin of the same name wins. Plugins in other
  prefixes work as absolute paths.
- **Detecting a Windows plugin.** From the file, not the folder: a
  single-file `.vst3`, or a bundle's `Contents/x86_64-win/*.vst3`, that
  starts with a PE header (`MZ`). Its machine type says win64 or win32.
  The probe records it on the `Plugin` (`binary: win64`), and the helper
  passes Carla `BINARY_WIN64` instead of `BINARY_NATIVE`. Probing works the
  same way: Carla's Dummy engine loads bridged plugins (0.9 s for
  Supermassive, results cached like any VST3).
- **Wine prefix.** Carla finds it from the plugin's path (the folder that
  holds `drive_c`), else `$WINEPREFIX`, else `~/.wine`. The `wine` on PATH
  is used.
- **Hosts.** Only `driver: carla` PluginHosts can run them; a Windows
  plugin on a jalv host is a validation error that says so.
- **Windows (GUIs).** Shown through the bridge like a native plugin's:
  `r7sctl window`, the tray and `ui:` work unchanged.
- **Presets.** Loading a `.vstpreset` works: the class ID check is skipped
  when the plugin's is unknown. Saving needs the plugin's class ID, which
  r7s reads from a Linux plugin's factory with ctypes; a Windows `.dll`
  can't be loaded that way. `r7sctl preset save` explains that for now.
  Options for later: a tiny Windows helper that asks the factory (built
  with mingw), or taking the ID from a `.vstpreset` the plugin or another
  host wrote.
- **Startup.** The first Windows plugin starts `wineserver`, which can
  take a few seconds; later ones are quick (0.2 s for Supermassive).
- **Not in the first version:** VST2 and 32-bit Windows plugins (both
  added next; see "VST2 plugins"), and yabridge (it isn't packaged for
  Ubuntu, and its stable release has broken mouse input on Wine 9.22 and
  later).

Verified on 2026-12-13 with Valhalla Supermassive 6.0.1 (Windows VST3)
under Ubuntu's Wine 10.0 and Carla 2.5.10, outside r7s: it loaded through
the bridge (2 in, 2 out, 19 parameters), passed audio (a 0.1 s noise burst
left a reverb tail of -28.6 dB, then -34.5 dB, at 100 % mix), probed in the
Dummy engine, and its window took knob drags and preset changes. Then in
r7s: found by name in the Wine folder and probed (2.5 s), it ran on a shared
Carla host after native Vital (`Ready` in 2.8 s); `mix` applied live gave a
dry note with silence after release at 0 and a -29.3 dB tail 0.6-1.6 s after
release at 1; `r7sctl window open verb` showed its window at Mix 100 %.

## VST2 plugins

**Status:** Linux VST2s are supported like VST3s; Windows ones (64- and
32-bit) are experimental, as above. Many free Windows plugins exist only as
VST2 `.dll` files, often 32-bit ones from the 2000s.

- **In rigs:** a `vst2:` key on a `driver: carla` PluginHost, like `vst3:`:
  a plugin name or an absolute path. The name is the file's name without
  `.so`/`.dll` (`vst2: Delay Lama`, `vst2: MVerb-vst`). `preset:` loads an
  `.fxp`/`.fxb` file or one of the plugin's own programs; see "VST2
  presets".
- **Where r7s looks:** `$VST_PATH`, else `~/.vst`, `/usr/local/lib/vst`,
  `/usr/lib/vst`, then the Wine prefix's usual VST2 folders: `Common
  Files/VST2`, `VSTPlugins` and `Steinberg/VstPlugins` under both `Program
  Files` and `Program Files (x86)`. VST2 folders are often organized by
  vendor, so each is searched recursively; the first file of a name wins.
  Carla's own `carla.vst` is skipped.
- **Platform:** from the file: an ELF `.so` is native (64-bit; a 32-bit
  `.so` is refused), a `.dll`'s PE header says win64 or win32.
- **Metadata:** the same Carla probe as VST3 (`--probe PATH PLATFORM
  FORMAT`, cache shared, `format: vst2` on the `Plugin`). Parameters get
  symbols from their names and take 0..1, as VST3s do. Carla names a
  bridged (Windows) plugin's MIDI ports `event-in`/`event-out`, and a
  native one's `events-in`/`events-out` (first thought to depend on the
  format; a native VST2 synth, Vital, showed otherwise), so the `Plugin`'s
  ports carry Carla's names for its platform, and
  `jack_port_name` uses them for every non-LV2 Carla plugin. The code stays in `r7s.vst3`,
  with a `fmt` argument: lookup, probe and cache are the same for both.
- **32-bit Windows plugins** need Carla's `carla-bridge-win32.exe` and
  `jackbridge-wine32.dll` (`sudo apt install carla-bridge-win32
  carla-bridge-wine32`; they install cleanly). That alone isn't enough on
  Ubuntu: its `wine` runs 32-bit programs inside a 64-bit process (new
  WoW64), where the 32-bit `jackbridge-wine32.dll` (a Linux library) can't
  load, and the bridge stops with "A JACK or Wine library is missing".
  Wine's classic 32-bit loader (`/usr/lib/i386-linux-gnu/wine/wine`, from
  `wine32:i386`) loads it, if it shares the prefix's 64-bit `wineserver`
  (it refuses to start its own 32-bit one in a 64-bit prefix) and that
  server's desktop process (`explorer.exe`; without it the bridge hangs).
  So the Carla helper writes a small `wine` launcher into
  `$XDG_RUNTIME_DIR/r7s-wine/` and hands Carla that folder: it starts the
  64-bit wineserver (persistent for 30 s) and desktop if they aren't
  running, then runs the program with the 32-bit loader. Carla starts
  64-bit bridges with the `wine64` next to it: a script that runs Wine's
  64-bit loader (not a link: the loader finds its files from the path it
  was started by, and fails with "could not exec the wine loader").
  Used only when the 32-bit loader is installed; elsewhere Carla gets
  plain `wine`.
- **system-check** adds the 32-bit bridge files and the 32-bit loader
  (info unless the Wine VST2 folders hold a 32-bit plugin).

Verified on 2026-12-13 with Delay Lama 1.1 (2002, 32-bit VST2) under Wine
10.0 and Carla 2.5.10, outside r7s, from a cold Wine prefix through the
launcher: it loaded in 1.1 s (0 in, 2 out, MIDI in/out, 4 parameters, a
window) and fed Supermassive; three held notes measured -21.6, -19.9 and
-17.3 dB from Delay Lama and -32.7 to -24.1 dB after the reverb, with a
-24.2 dB tail 0.2-1.2 s after the last. Then in r7s, from a cold Wine:
`r7sctl plugins inspect 'vst2:Delay Lama'` found it in `Program Files
(x86)/Common Files/VST2` and probed it (2.5 s); a rig of Delay Lama into
Supermassive (VST3, win64, `mix: 0.5`) into the speakers, both on one Carla
host, was `Ready` in 4.3 s; notes from VirMIDI measured -21.4 to -15.5 dB
from Delay Lama and -24.1 to -17.8 dB after the reverb, whose tail was still
-64 dB 4-5 s after the last note (Delay Lama's own: -130 dB); `r7sctl
window open lama` showed its window. A Linux VST2 (`vst2: MVerb-vst`, from
dpf-plugins) probed too.

## VST2 presets (.fxp, .fxb)

A rig's `preset:` on a VST2, and `r7sctl preset save` for one, like VST3s.

- **The files** (Steinberg's fxprogram/fxbank, big-endian): `CcnK` | size |
  kind | version | fxID (the plugin's 4-byte unique ID) | fxVersion, then
  by kind: `FxCk` a program of parameter values (count, name[28],
  floats); `FPCh` a program as an opaque chunk (count, name[28], size,
  bytes); `FxBk` a bank of `FxCk` programs (count, 128 bytes, in version 2
  starting with the current program); `FBCh` a bank chunk (count, 128
  bytes, size, bytes). `.fxp` holds a program, `.fxb` a bank; r7s goes by
  the kind inside, not the suffix. `r7s.fxp` reads and writes them
  (standard library only: the Carla helper uses it).
- **`preset:` names**, in order: a path (absolute or `~`, or ending in
  `.fxp`/`.fxb`); a file in `~/.vst/presets/<Vendor>/<Plugin>/`
  (then `/usr/local/share/vst/presets`, `/usr/share/vst/presets`), by name
  without the suffix; one of the plugin's own programs, by name (Delay
  Lama's `Dorje`), which the probe records. Validation checks the file
  parses and its fxID is the plugin's.
- **The unique ID.** Carla reports it for native plugins; through the
  Wine bridge it reports 0, so the probe asks Carla's discovery tool
  (`carla-discovery-win64.exe`/`-win32.exe` under the launcher, 0.3-0.5 s).
- **Chunks need an option.** r7s added plugins with Carla options 0, which
  turns `USE_CHUNKS` off: Carla then neither returns nor takes a VST2's
  state. The helper turns it on for each VST2 that supports it. A bridged
  plugin's state is empty until `prepare_for_save` asks the bridge for it.
- **Loading** depends on where the plugin runs, as tested with Carla 2.5.10:
  - Through the Wine bridge, Carla's chunk is a whole `.fxb` file (the
    bridge hosts plugins through JUCE, which reads and writes fx files):
    `FxBk` for a parameter plugin (Delay Lama, all its programs), `FBCh`
    for a chunk plugin (Supermassive). It applies those two, but not
    `FPCh` or `FxCk`, and only version 1 banks (JUCE refuses newer, with no
    error). So banks go to Carla as version 1, an `FPCh` is rewritten as a
    one-program `FBCh`, and an `FxCk`'s values are set one by one. The
    bridge keeps the plugin's current program when it loads a bank, so the
    helper then selects the bank's (version 2 files record it; r7s writes
    version 2 only when it isn't the first program, for JUCE hosts' sake).
  - Native, Carla's chunk is the plugin's own (Vital's starts with JSON),
    so r7s unwraps `FPCh`/`FBCh` and hands Carla the chunk; `FxCk` values
    are set one by one, and an `FxBk` loads its current program (version 2)
    or its first.
  - Then the rig's `parameters` win, and parameters the rig doesn't set are
    left to the preset (as for VST3).
- **Saving** (`r7sctl preset save ID NAME`): bridged, the file is Carla's
  chunk as it is (`NAME.fxb`); native with chunks, the chunk wrapped as an
  `FBCh` (`NAME.fxb`); native without, the current values as an `FxCk`
  (`NAME.fxp`). It goes in `~/.vst/presets/<Vendor>/<Plugin>/`; Windows
  plugins can be saved, unlike VST3s, as no class ID is needed.
- **Program chunks into banks.** Carla only ever passes a bank chunk, and
  some plugins keep bank and program chunks apart: TAL-U-No-62's bank is
  its 120 programs' 1,232-byte chunks end to end, and a program's `FPCh`
  passed as a bank left it silent. So for an `FPCh` the helper first gets
  the plugin's bank; when it's exactly (programs x the preset's chunk size)
  long, the preset is written into the current program's slot and the
  whole bank is sent. Otherwise the program goes as a one-program bank,
  which is right for plugins whose program and bank chunks are the same
  (JUCE plugins: Supermassive). Passing the `.fxp` itself doesn't work.
- **Not covered:** loading a whole `FxBk` bank into a native plugin's
  programs (r7s loads one program), and program chunks for plugins that
  keep bank and program chunks apart in some other layout.

Verified on 2026-12-13 with Carla 2.5.10. The parser read all 258 `.fxp`/
`.fxb` files from an old TAL-U-NO-62 preset folder (`FPCh` and `FBCh`) and
rebuilt each identically; 12 zero-filled ones are reported as damaged. In a
rig of Delay Lama (win32), MVerb (native, values) and Vital (native, chunk),
`r7sctl preset save` wrote an `FxBk` .fxb, an `FxCk` .fxp and an `FBCh`
.fxb. Loading them with no rig parameters: Delay Lama's saved `delay: 0`
left silence after release where its default echo measured -32.4 dB, and
MVerb's and Vital's state read back equal to what was saved. A TAL preset
on Delay Lama fails validation (ID 23d5, not AnDl). This testing found two
bugs, fixed: bridges refusing version 2 banks, and native VST2 MIDI ports
(`events-in`, not `event-in`), which left a native VST2 synth Starting.
Then the plugin those TAL presets came from, TAL-U-No-62 (2009, 32-bit),
found in the same backup: `80sBrassSaw_-_01.fxp` left it silent until the
program-into-bank splice; with it, a held C2 measured -22.4 dB with 463 zero
crossings/s against its `Startup` program's -20.7 dB and 197/s.

## Isolating Windows plugins

On a `process: shared` Carla host, each Windows (bridged) plugin gets a
Carla helper of its own; native plugins keep sharing one. `process:
perPlugin` is unchanged (every plugin alone), and is now the default.

- **Default: `perPlugin`.** Reliability first: a Carla crash of any kind
  (the bridge race below, or a plugin's own, like TAL-BassLine-101's under "Still seen") then stops
  one plugin, which r7s restarts on its own backoff, and the rest of the rig
  keeps playing. The cost is the same per plugin as measured below for
  Windows plugins, about 15 MB and 1.5 % of a core, which a rig of a dozen
  or two plugins affords on any machine that runs Wine plugins at all.
  `shared` stays for small machines and large native rigs; it still
  isolates Windows plugins. A stored PluginHost without `process:` switches
  to `perPlugin` when r7sd is upgraded, restarting its plugins once.

- **Why.** A bridged plugin's DSP already runs in its own Wine process, so
  a plugin that crashes inside Wine takes down only its bridge. But each
  bridge also has a host-side half (Carla's `CarlaPluginBridge`) inside the
  helper, and a failure there kills the helper and every plugin in it. One
  was found importing old 32-bit plugins: loading 12 instruments and then
  FerricTDSmkII on one shared host crashed Carla 3 times out of 3, in r7s
  and in a bare Carla engine without r7s. Carla's engine got a buffer-size
  change from PipeWire (512 to 256 frames) while Ferric's bridge was still
  starting; the bridge had taken its buffer size when it was created and
  missed the change, Carla then failed `frames <= fBufferSize` in
  `CarlaPluginBridge.cpp` hundreds of times and segfaulted. Ferric alone
  loaded 5 times out of 5; it starts slowly (2-7 s against 0.6 s for the
  others), which widens the window. The buffer size changes when the
  graph's latency needs change (another program starting or stopping
  audio), which r7s doesn't control.
- **Why not detect risky plugins ahead of time.** Nothing in the plugin file
  predicts it: it's a race in Carla that any bridged plugin can hit, more
  likely the slower it starts. Timing a plugin's start in the probe would
  only guess.
- **Why only bridged plugins.** Native plugins go through Carla's in-process
  code paths, which are tested much more widely, and they're cheap to
  share. Wine adds the bridge protocol, Wine itself and old plugins written
  for other hosts. Isolating everything is already one setting away
  (`process: perPlugin`).
- **Why not lock the buffer size.** Forcing PipeWire's quantum
  (`clock.force-quantum`) changes it for the whole system.
- **How.** The Carla backend decides per plugin: a plugin whose `platform`
  isn't `native` gets its own helper (its own Carla engine, in a working
  folder of its own like `perPlugin`'s) even when the host is `shared`.
  Nothing else changes: the instance isn't `shared`, so its death is a
  plugin `Crashed` event with per-plugin backoff, not a `HostCrashed` that
  restarts the host's other plugins. The host's info lists all its helper
  processes. No new field: if a reason to keep bridged plugins in the
  shared helper turns up, a host setting can be added then.
- **One JACK client name per helper.** Every helper used to open Carla's
  engine as `r7s-host-<host>`. PipeWire renames a second client of the same
  name (`r7s-host-carla.121`), and the plugin clients in that process then
  get its name as a prefix (`r7s-host-carla.121/r7s-ferric:input_1`), so
  r7s never found their ports and the rig stayed `Progressing`. That was
  already true of `perPlugin` hosts with more than one plugin. A helper of
  one plugin now names its engine `r7s-host-<host>-<id>`; the shared one
  keeps `r7s-host-<host>`.
- **Cost.** One more Carla engine (a Python process with Carla's library,
  and one more JACK client) per Windows plugin. Measured on an i7-1270P with
  the 18-plugin rig above (17 Windows VST2s, 1 native), one run before and
  one after, 30 s idle and 30 s playing chords into every instrument; CPU in
  % of one core, memory as PSS (shared pages split between processes):

  | | before (shared) | after (isolated) | change |
  |---|---|---|---|
  | Carla helpers | 1 | 18 | +17 |
  | Memory, all r7s, Carla and Wine processes | 1306 MB | 1578 MB | +273 MB (about 15 MB per Windows plugin) |
  | CPU idle | 151.5 % | 174.4 % | +23 % (about 1.4 % per plugin) |
  | CPU playing | 254.2 % | 279.4 % | +25 % |
  | Ready after apply | 35.8 s, with a Carla crash | 27.6 s | |

  The Wine bridges themselves are most of the cost either way (948-962 MB,
  106-112 % idle, about 200 % playing); the change is almost all in the
  helpers (78 MB to 336 MB, 18.7 % to 34.5 % idle). For a rig of only native
  plugins nothing changes.
- **Still seen.** In the second run after the change, the shared helper,
  holding only the native TAL-BassLine-101, segfaulted once (no bridge
  assertion) while the last plugins loaded, during xruns; r7s restarted it
  alone, and the rig was `Ready` in 27.6 s. A load with the `perPlugin`
  default showed whose it is: TAL-BassLine-101 crashed in a helper of its
  own (exit -11, restarted 1 s later, `Ready` in 27 s) while the other 17
  plugins played on. So it's that plugin's old Linux build, in 2 of 4 loads,
  not Carla; it is exactly the case `perPlugin` contains.

## Decision log (2026-11-15)

| Question | Decision |
|---|---|
| Control plane | Daemon API over a Unix socket, plus a state store |
| Parameter drift | Structure is reconciled continuously; parameters only on apply |
| First backend | jalv (mod-host and Carla later) |
| Multi-rig banks / Program Change | Deferred to v2. "Scene" is reserved for parameter snapshots |
| Primary kind name | `Rig` (selector: `ActiveRig`) |
| MIDI mapping | Inline on the parameter |
| Plugin formats | Format-tagged (`lv2:` / `vst3:` / `clap:`), LV2 only in v1, optional local `bundle:` |
| Plugin references | Full IDs only, no aliases |
| Graph ownership | Only what r7s created |
| File layout | Same as kubectl: file, stream, directory, stdin |
| Structural changes | Incremental reconcile |
| Web UI | Plugin nodes with port-labeled edges, a port-view toggle, read-only |
| LV2 metadata | Pure-Python TTL parsing (rdflib), with lilv as an optional fast path |
| Devices without USB/PCI IDs | `alsa:` card id (Pisound, onboard, virtual) |
| CC input path | ALSA sequencer, not a JACK MIDI client, to stay out of the RT graph |
| Hardware backend | PipeWire only in v1 (jackd: plugins work, device edges don't) |
| Endpoint ambiguity | Optional `capture:`/`playback:` selectors on Device |
| Journal access | journald native socket protocol, no libsystemd binding |
| Web UI exposure | `127.0.0.1:7377` by default; LAN only by explicit `ui.listen`; read-only either way |
| Web UI assets | Vanilla JS + SVG, own layered layout, no CDN (works offline) |
| Hotplug | Kernel uevents via netlink, plus re-reads at +0.5/2/5s |
| Native plugin windows | Not in v1; jalv can't show one and stay controllable. Carla driver (v2) |
| Non-control plugin state | `preset:` per plugin (label or URI); file presets launched by path |

## Decision log (2026-12-04)

| Question | Decision |
|---|---|
| Choosing how plugins run | A `PluginHost` kind (like Kubernetes `RuntimeClass`) names a driver and its settings; rigs refer to it by name |
| Where `host:` goes | On the plugin, with a rig-wide default; Config `defaultHost` below that; built-in `jalv` last |
| Mixing hosts in one rig | Allowed; everything meets in JACK |
| Driver capabilities | Declared in driver code (formats, UI, presets); validation checks plugins against them |
| Config `backend` | Removed (it never chose anything); replaced by `defaultHost` |
| Config `jalvPath` | Deprecated; becomes `PluginHost.spec.jalv.path` |
| Config `display` | Moved to `PluginHost.spec.display` (common field, not per driver); the host's `display` decides whether windows are possible |
| Shared-process hosts | An instance may be a slot in a shared process; a host crash is one event and one restart |
| Naming | `PluginHost` / `host:` / `driver:`, not "backend" (the audio term, and no clash with `log.backend`) |
| Carla build | The distro package (2.5.10); r7s drives Carla's engine library from its own helper, so nothing to patch |
| Carla process model | Multiple-clients engine mode: one JACK client per plugin (`r7s-<id>`) in both `shared` and `perPlugin` |
| Carla port names | Map LV2 symbols to Carla's name-based ports from TTL metadata; YAML endpoints don't change |
| Carla presets | Loaded as Carla programs, matched by label |
| CLAP | Not in Carla 2.5.10; needs a newer Carla, later |
| A window the user closes | Stays closed; reopened from the tray or `r7sctl window open`, or when an apply changes `ui`/`display` |
| Meaning of `ui: true` | Open the window at start; any plugin on a host with windows (not `display: never`) can be opened later |
| Getting a window back | A desktop tray (`r7sctl tray`) listing plugins, plus `r7sctl window open/close` on the same API |
| Tray toolkit | Qt `QSystemTrayIcon` from the system's PyQt5 (a Carla dependency), run under `/usr/bin/python3`; no pip Qt |
| `ui` / `display` changes on drivers with windows | Applied live; no restart |
| VST3 metadata | Probed through Carla's Dummy engine on first use, cached by bundle mtimes; converted to the LV2 `Plugin` model |
| VST3 parameter names | Symbols derived from parameter names by one shared function in r7sd and the helper |
| VST3 parameter values | Normalized 0..1, as Carla exposes them; units in the display name |
| Windows VST3s (e.g. a Windows installer) | Not supported; native Linux builds only |
| VST3 state | Standard `.vstpreset` files in the SDK's preset folders, converted to and from Carla's JUCE chunk; `preset:` on the plugin |
| Saving VST3 state | `r7sctl preset save PLUGIN NAME`; r7sd writes the file, the rig is unchanged |
| Rig parameters with a VST3 preset | Only explicit values are sent; others keep the preset's |
| Standalone programs (emulators, synth apps) | An `App` kind (command, audio, MIDI), machine-specific like Device; rigs use `app: NAME` |
| Windows plugins | Carla's own Wine bridge (`BINARY_WIN64`), not yabridge: it's in Ubuntu's Carla, needs only Wine, and its windows take input on Wine 10. Same `vst3:` key, detected from the PE header. Experimental |
| VST2 | Same Carla probe and lookup as VST3 (`vst2:` key); 32-bit Windows plugins through Wine's classic 32-bit loader via a launcher the helper writes, since Ubuntu's WoW64 `wine` can't load Carla's 32-bit jackbridge |
| VST2 presets | `.fxp`/`.fxb` loaded by kind, adapted to what Carla applies (bridge: banks only; native: raw chunks); saved from Carla's chunk, or values as `FxCk`. Unique IDs of bridged plugins from Carla's discovery tool |
| App status | Experimental: every program met so far needed its own case. `validate` says so on each App; docs and CLAUDE.md steer to an LV2/VST3 plugin when the instrument has one |
| App audio | ALSA programs get `PIPEWIRE_ALSA` with `node.name = r7s-<id>` and `node.autoconnect = false`, so r7s wires them like plugins |
| App MIDI | r7sd makes a sequencer port the program subscribes to at startup (`{midi}`), then connects rig MIDI sources into the program's own port with third-party subscriptions |
| An app's window | The program itself: `ui` starts it, closing it (exit 0) is a user close, not a crash; tray and `r7sctl window` hide and show a running app (it keeps playing), or start a stopped one |
| App presets | Named in the App: MIDI (program change, bank, CCs, raw) sent from r7s's own port `presetDelay` after the app opens its MIDI input, on every start and live on apply; or `args` added to the command. Absolute messages, never relative knob turns |
| Stopping an app | `WM_DELETE_WINDOW` first, so programs save state, then SIGTERM, then SIGKILL |
| Windows plugins on a shared Carla host | Each in a Carla helper of its own, so a crash in Carla's bridge code takes down one plugin, not the host; native plugins still share. No setting for now |
| Default Carla `process` | `perPlugin` (was `shared`): a crash stops one plugin; about 15 MB and 1.5 % of a core per plugin. `shared` is opt-in |
| Hardware synth presets | Named on the Device (`presets`, the App preset model without `args`); a Rig picks one per device in `devices:`. Sent from r7s's own sequencer port to the device's first MIDI input `presetDelay` after it appears, once per appearance and on a changed preset |
| Carla's OSC server | Off in both engines: r7s never uses it, and Carla binds it to every interface. r7sd's only network listener is the web UI, on 127.0.0.1 by default |
| Dead bridged plugins | The helper watches each plugin's active flag (Carla's only sign a bridge died) and reports it; r7sd restarts that plugin like any crash, after removing the dead one |
