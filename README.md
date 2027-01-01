![LOUDNESS logo](assets/loudness.png)
![FORK ME logo](assets/fork-me.png)

Loudness is a lightweight audio player intended to preserve audio bit-perfectly
by default. Its modular architecture is designed to support multiple sources,
controllers and audio backends. The current focus is ALSA output, Qobuz and
internet radio sources, experimental live ALSA capture, and Stream Deck control.

**Development status:** Qobuz playback and queue control, internet radio,
gapless playback and the Stream Deck display have been exercised on the Pi.
The console and Stream Deck are the current control surfaces. IR-Droid volume
sending is optional. Local file browsing, IR receiving and a web/API controller
remain future work.

## Architecture

Loudness separates control, source selection and audio rendering. Control
surfaces send source-independent intents through the internal `PlayerController`
and read state from the same interface. Source adapters expose their own
capabilities, queues and playback state. The source manager serialises source
changes and grants one source ownership of the audio output at a time.

A Qobuz or radio source supplies a playable resource and metadata. The playback renderer
controls decoding and timing, optionally applies DSP, then writes PCM to an
audio backend. Sources and controllers use these boundaries without owning
hardware-specific device details.

```mermaid
flowchart TD
    C["Control surfaces"] --> PC["PlayerController"]
    PC --> SM["Source manager"]
    SM --> Q["Qobuz source adapter"]
    SM --> R["Radio source adapter"]
    SM --> L["Named capture source"]
    L --> CAP["PyAV ALSA PCM capture"]
    CAP --> G["Optional input gain"]
    G --> DSP
    Q --> PR["PlayableResource"]
    R --> PR
    PR --> AP["AudioPlayer / renderer"]
    AP --> D["PyAV decoder"]
    D --> DSP["Optional DSP"]
    DSP --> B["Audio backend: ALSA"]
```

The source manager currently arbitrates one physical ALSA output. Qobuz and
radio have separate source state and playback sessions, but both reach the same
PCM/DSP output stage. Named live inputs also use PyAV and the same PCM/DSP
output, with optional digital input gain. The boundaries are intended to let us add sources,
control surfaces and backends without coupling them to one another.

### Internal design principles

| Boundary | Responsibility |
| --- | --- |
| Control surface | Convert a button, console command or future remote input into a source-independent player intent. |
| Player control | Publish one current state and route supported commands to the selected source. |
| Source adapter | Own source-specific state, capabilities, queues and resource selection. |
| Source manager | Serialize handovers and ensure only one source owns playback output. |
| Renderer and audio path | Decode a playable resource, preserve native format where possible, apply optional DSP and write PCM. |
| Audio backend | Own hardware access and backend-specific format handling. ALSA is the current backend. |
| Optional processing | Default to the configured room correction profile; keep the bypass path free of gain or resampling. |

### Qobuz Connect integration

Loudness uses [qobuz-proxy](https://github.com/leolobato/qobuz-proxy) as a pinned
dependency rather than reimplementing Qobuz authentication and Connect
protocols. The dependency is pinned to commit
`9d04c29dd658df045d231fbf3a05325af14713cf` (1.9.0) in
[`pyproject.toml`](pyproject.toml). Loudness starts its `QobuzProxy`
application in-process.

```mermaid
flowchart TD
    QC["Qobuz Connect"] <-->|"One WebSocket"| P["qobuz-proxy"]
    P --> QR["Renderer adapter"]
    P --> CA["Controller adapter"]
    QR --> LP["Loudness playback path"]
    CA --> PC["PlayerController"]
    PC --> QS["Qobuz source adapter"]
```

The two integrations have distinct jobs:

- **Renderer path:** qobuz-proxy handles sign-in, discovery, Connect sessions,
  quality negotiation, signed stream URL resolution and renewal, and listening
  reports. Its backend adapter gives the resolved resource to Loudness's
  playback path.
- **Controller path:** Loudness registers a controller role alongside the
  renderer in the initial join. It observes Qobuz's authoritative queue and
  state, then sends transport requests through the controller role. Both roles
  share one visible device, one WebSocket and one token; Qobuz remains
  authoritative for its cloud queue.
- **Lifecycle:** qobuz-proxy owns authentication and connection lifecycle,
  including reconnect and token renewal. Loudness invalidates its queue mirror
  on disconnect and does not replay stale commands after reconnect.

The qobuz-proxy source is unmodified. The integration uses scoped runtime
adapters around version-sensitive upstream internals, including backend
creation, source takeover, the WebSocket manager and the join encoder. Those
adapters are restored on shutdown. The pinned dependency and regression
coverage make the integration points explicit; review them and rerun the suite
before changing the pin.

### Audio rendering and the ALSA backend

Both Qobuz and radio use PyAV for decoding and Loudness's PCM/DSP output stage.
The decoder is isolated in `audio/pyav_decoder.py`; it accepts resolved stream
URLs now and can support files through the same boundary later. PyAV handles
container parsing and codec decoding while Loudness controls sample flow,
playback timing, seeking, source handover and gapless preparation.

Native calls run in worker threads. Blocking ALSA writes provide backpressure
before the next PCM block is decoded. Cancellation waits for an in-flight
native call to finish before closing its handle. This keeps decoding and output
under Loudness's control without making control surfaces responsible for audio
device details.

The current backend opens the ALSA hardware endpoint as S32_LE and keeps the
source sample rate and channel count. With DSP bypassed, FLAC sample values are
preserved: 16-bit PCM is left-aligned with 16 zero low bits; packed 24-bit PCM
gets eight zero low bits; PyAV's already left-aligned 24-bit S32 samples pass
through unchanged. No software mixer, resampling or normal volume adjustment
is applied. Lossy codecs may need sample-format conversion. Playback position
is estimated from frames written minus ALSA delay.

DSP is optional and source-independent. Profiles run after decoding and before
ALSA. The bypass path forwards S32 bytes unchanged or losslessly pads narrower
samples without importing NumPy/SciPy or running floating-point filters. We
retain the previous FLAC subprocess decoder only as a reference and diagnostic
option; PyAV is the default and radio always uses PyAV.

### Design decisions

| ADR | Decision | Status |
| --- | --- | --- |
| [001](docs/adr-001.md) | URI resource boundary, PyAV and native ALSA | Implemented |
| [002](docs/adr-002.md) | Hybrid queue ownership | Retained; connection design superseded by ADR-006 |
| [003](docs/adr-003.md) | Source ownership and exclusive audio output | Implemented; ongoing takeover testing |
| [004](docs/adr-004.md) | Optional shared DSP profiles | Implemented; automated validation complete |
| [005](docs/adr-005.md) | Unified in-process player control and state | Implemented; live Pi testing passed |
| [006](docs/adr-006.md) | Single WebSocket, initial dual-role join | Implemented; standalone and integrated live Pi tests passed |

## Implementation and roadmap

| Component | Current status |
| --- | --- |
| Control and state | Internal player facade, source adapters, capability-aware commands, immutable snapshots, and latest-state subscriptions are implemented. |
| Qobuz source | Qobuz renderer and controller roles share one session. Main queue visibility, metadata, transport and reconnect handling are implemented and tested on the Pi. |
| Internet radio | Eight configurable presets, artwork, selectable playback and initial Qobuz takeover are implemented. |
| Live capture | Named ALSA inputs through the shared PCM/DSP and spectrum path, with optional digital gain. |
| Renderer and playback | PyAV resource decoding, seeking and gapless handling are implemented; continue testing unusual formats and queue changes. |
| Audio backend | ALSA S32_LE output is the current backend. Additional backends remain future work. |
| DSP | Native-rate filters, profiles, live transitions and profile volume-step offsets are implemented. Confirm cost and adjustment behaviour on the Pi. |
| Control surfaces | Console and Stream Deck display/transport are implemented. IR-Droid amplifier volume sending is optional; IR receiving and web/API control remain future work. |
| Local files | PyAV file decoding and seeking work; browsing, a file queue and source adapter remain to be implemented. |
| Deployment | MVP launcher is available. Service configuration, long-running resilience and observability remain. |

## Run the MVP

Use Raspberry Pi OS, Git, uv, Python 3.10+ and libasound. The Python dependencies
include PyAV, NumPy and SciPy. The optional FLAC reference decoder and byte-capture
tests require the `flac` command; radio codec fixture tests use `ffmpeg`. IR
volume sending additionally needs the Pi's `ir-ctl` utility and access to its
LIRC device.

```sh
sudo apt install alsa-utils flac ffmpeg
cd ~/src/loudness
git fetch origin
git switch main
git pull --ff-only
sh mvp.sh
```

By default, the console shows INFO and above, with Qobuz proxy chatter
restricted to WARNING and above. Use `sh mvp.sh --log-level DEBUG` to
diagnose Loudness, or `sh mvp.sh --qobuz-log-level DEBUG` for upstream
Qobuz diagnostics. The old `--quiet-qobuz` flag remains a deprecated
alias for `--qobuz-log-level WARNING`. The ALSA device shorthand still
works (e.g. `sh mvp.sh hw:USB,0 --log-level DEBUG`).

Stop other players or controllers that would compete for ALSA or the same
speaker identity first. If a production `qobuz-proxy.service` is running,
temporarily stop it with `sudo systemctl stop qobuz-proxy.service` and restore
it after leaving Loudness.

**Lower the amplifier volume before pressing Play.** Loudness advertises a
fixed-volume endpoint (100% digital volume). Control listening volume at the
amplifier even if the Qobuz app shows a slider.

On the first run, sign in via the local web UI (default
[http://streamer.local:18689/](http://streamer.local:18689/), substitute the Pi's
address as needed). Select **LOUDNESS** in the Qobuz app.
Only one Loudness device should appear; both roles use its configured identity.

Qobuz is the selected source at startup. Use the commands below in the same
terminal. `quit` or Ctrl+C stops the application. In a non-interactive terminal
the MVP runs without console input.

### Stream Deck now playing (development)

For the original 15-key (5×3) Stream Deck, stop the former controller that owns
the USB device. Install the HID and font prerequisites on Raspberry Pi OS:

```sh
sudo apt install libhidapi-libusb0 fonts-dejavu-core fonts-noto-cjk
sh mvp.sh --streamdeck
```

It reads the common PlayerController state subscription. Album artwork is
cropped to fill the complete gap-aware 5×3 canvas; the upper two rows are dimmed
by 65% by default, while the bottom row retains normal artwork brightness with bold uppercase
track title with a thin black outline on the same virtual canvas (30-pixel
physical key gaps are omitted from both artwork and text). Japanese/CJK track
titles use Noto Sans CJK JP Bold when installed; Latin titles retain DejaVu
Sans Bold. Short titles are static, longer titles
scroll continuously with a pause at the start and end. The top-left key
toggles play/pause, followed by previous and next. The two outer-right keys
send volume down/up to the selected volume backend when one is available.
The play/pause icon shows the action taken at press time. Icons remain visible
while held and fade after release over `control_fade_seconds` (default 1 second,
range 0–10; zero hides immediately), leaving the idle display clean. Artist, album and technical metadata are
not rendered.
Radio presets with an optional `image_url` use the same artwork path and cache
as Qobuz, with the station name in place of the title. Missing or failed artwork
uses a dark background and the station name.
When playback stops and metadata is absent the display clears.

Image download/decode and HID rendering are independent of PCM playback.
A failed or absent device leaves playback running; restart to retry.
Use the existing udev permissions for the Stream Deck.
The brightness is 50%; the default animation target is 24 FPS. The launcher creates
`config/streamdeck.yaml` if missing; change the pauses, target frame rate, speed or title colour and restart:

```yaml
scroll_start_hold_seconds: 2.5
scroll_end_hold_seconds: 3.0
scroll_fps: 24
scroll_speed_px_per_second: 48
track_text_colour: "#666666"
track_text_outline_colour: "#000000"
track_text_outline_width: 2
background_shading_percent: 65
volume_target: auto
control_fade_seconds: 1.0
```

The refresh interval includes render and USB time; slower hardware may miss
frames rather than queue them. Existing files missing the new fields get the
defaults automatically. Background shading accepts 0–100 percent (0 is unchanged artwork, 100 is black) and affects only the upper two rows. Both title and outline colours are quoted RGB hex codes. Outline width is 0–8 pixels (0 disables it). A lighter
shade can improve contrast on bright artwork. `volume_target` accepts
`auto`, `qobuz`, `amplifier` or `none`. Auto prefers an available Qobuz
volume backend, then an amplifier backend. Explicit choices do not fall back.
Volume controls remain inactive when the selected backend is unavailable.
The IR amplifier backend is registered and disabled by default. Qobuz volume is
fixed in this build. Set `none` to disable volume actions on the Stream Deck.

### Optional IR-Droid volume sending

The optional transmitter uses the IR-Droid v3 and Audiolab RC-5 codes
from the earlier controller implementation. The copied volume codes are down
`0x1611` and up `0x1610`. Install the Linux IR tools and confirm the device
path reported on the Pi:

```sh
sudo apt install ir-keytable
ls -l /dev/lirc*
```

Enable sending in the generated `config/infrared.yaml` and check the device
and codes. The example defaults to `/dev/lirc0`. Loudness runs as the service
user without sudo and needs write access to the LIRC device. If you already
installed the udev permissions for the earlier controller, they should still
apply; check the device owner and group with `ls -l /dev/lirc0`.

For a fresh setup, install this persistent udev rule. It grants the `input`
group read/write access to the IR-Droid LIRC and input event devices, plus
write access to the receiver protocol setting (the receiver is not used by
this Loudness integration):

```sh
sudo tee /etc/udev/rules.d/70-irdroid.rules >/dev/null <<'EOF'
# IR Droid v3: LIRC TX, input RX, and protocol configuration.
SUBSYSTEM=="lirc", ATTRS{idVendor}=="04d8", ATTRS{idProduct}=="f58b", GROUP="input", MODE="0660"
SUBSYSTEM=="input", KERNEL=="event*", ATTRS{idVendor}=="04d8", ATTRS{idProduct}=="f58b", GROUP="input", MODE="0660"
ACTION=="add", SUBSYSTEM=="rc", ATTRS{idVendor}=="04d8", ATTRS{idProduct}=="f58b", RUN+="/bin/chgrp input /sys%p/protocols", RUN+="/bin/chmod g+w /sys%p/protocols"
EOF
sudo usermod -aG input pi
sudo udevadm control --reload-rules
sudo reboot
```

Replace `pi` if Loudness runs as another user. Reboot applies the rule and
group membership; alternatively, replug the transceiver and restart the
service after the user’s new group membership takes effect. With
`volume_target: auto`, the amplifier backend is selected when available
because the current Qobuz renderer has fixed volume. This integration sends
volume commands only; it does not start an IR receiver.

Automated tests use Pillow and a simulated device; run
`uv run python -m unittest -v` to include the rendering tests.

### Configuration

The launcher creates the writable files below from `config.example/` only when missing.
Changes to example files do not overwrite the existing user configuration.
Restart the MVP to reload edited YAML.

| File | Description |
| --- | --- |
| `config/alsa.yaml` ([example](config.example/alsa.yaml)) | Single Qobuz speaker, name, UUID, quality, ports and hardware output |
| `config/radio.yaml` ([example](config.example/radio.yaml)) | Radio station IDs, names, stream URLs, optional artwork/buffering and order |
| `config/capture.yaml` ([example](config.example/capture.yaml)) | Optional named ALSA live inputs and per-device digital gain |
| `config/streamdeck.yaml` ([example](config.example/streamdeck.yaml)) | Display, spectrum and volume routing settings |
| `config/dsp.yaml` ([example](config.example/dsp.yaml)) | DSP profiles, volume step offsets and enabled-by-default flag |
| `config/infrared.yaml` ([example](config.example/infrared.yaml)) | Optional IR-Droid transmitter device and RC-5 volume codes |
| `config/logging.yaml` ([example](config.example/logging.yaml)) | Console and diagnostic file log levels, colours, rotation and component overrides |
| `~/.local/state/loudness/credentials.json` | Cached sign-in managed by qobuz-proxy (uses `$XDG_STATE_HOME/loudness` if set) |

New installations default the shared device name to `LOUDNESS`. Edit the
speaker's `name` in `config/alsa.yaml` to customise it. Existing files are not
overwritten; retain the speaker's persisted UUID and restart. The app may
temporarily cache old names. The former controller configuration is no longer
read and can be left in place or deleted.


#### One-time move from the old .probe layout

Stop Loudness first. Before starting the updated launcher, run this from
the repository root. It copies only missing user settings, preserves the UUID
and moves existing credentials only if the destination does not already exist.
There is no automatic legacy migration in the launcher.

```sh
umask 077
state="${XDG_STATE_HOME:-$HOME/.local/state}/loudness"
mkdir -p config "$state"
chmod 700 "$state"
for f in alsa.yaml radio.yaml dsp.yaml streamdeck.yaml; do
    if [ -f ".probe/$f" ] && [ ! -e "config/$f" ]; then
        cp ".probe/$f" "config/$f"
    fi
done
if [ -f .probe/credentials.json ] && [ ! -e "$state/credentials.json" ]; then
    chmod 600 .probe/credentials.json
    mv .probe/credentials.json "$state/credentials.json"
fi
```

Start the new launcher and confirm playback and DSP/display settings. The
obsolete `.probe/config.yaml` and `.probe/controller.yaml` are not required.
Keep remaining legacy files until you decide to delete them. Running an
older release with the old launcher may require signing in again.

Use `aplay -l` to identify the USB DAC. Set the following fields on the
configured speaker while preserving its identity and ports.

```yaml
backend: local
audio_device: "hw:Interface,0"
audio_fixed_volume: true
```

Only explicit `hw:` devices are accepted. To override the configured device for
one run, use `sh mvp.sh hw:USB,0`. Older stub-probe configurations are translated
in memory to preserve the existing speaker identity.

Keep the credential cache, signed URLs and web/discovery ports private on a
trusted LAN. The local `config/` and legacy `.probe/` directories are ignored by
Git; only `config.example/` is tracked. The credential directory is private,
outside the checkout, with permissions 0700 (credential file 0600). The
launcher sets `QOBUZPROXY_DATA_DIR` to this state directory before importing
qobuz-proxy. Use a clean shell without unrelated production overrides.

### Console commands

| Command | Action |
| --- | --- |
| `source` | Show selected source |
| `state` | Show playback state, position, decoded PCM format and capabilities |
| `radio` | List presets |
| `radio lounge` | Switch to a radio preset |
| `radio <URL>` | Play a live HTTP(S) stream without saving it |
| `radio save <id> [name]` | Save the currently selected runtime URL to local radio.yaml |
| `device` | List configured live capture devices |
| `device fm1` | Select a named live capture input |
| `qobuz` | Stop the current live source and re-enable Qobuz playback |
| `play` / `pause` | Play/pause the active source (radio/capture pause stops the live stream; play reopens it) |
| `next` / `prev` | Navigate the Qobuz queue or cycle radio presets |
| `queue` | Display the active source queue (Qobuz tracks or radio presets) |
| `qobuz queue` | Inspect Qobuz queue when the shared session remains connected |
| `seek <ms>` | Request a Qobuz seek in milliseconds; radio rejects seeking. Live Connect seek validation pending. |
| `titles` | Resolve titles and artists for the first 30 queue rows; retry missing titles by repeating |
| `refresh` | Request fresh Qobuz queue and renderer state |
| `session-check` | Confirm the shared session and renderer activation without printing identifiers |
| `dsp` / `dsp status` | Display DSP state and available profiles |
| `dsp off` | Disable DSP (bit-perfect bypass) |
| `dsp room on` / `dsp room off` | Enable or disable room correction independently of loudness |
| `dsp loudness on` / `dsp loudness off` | Enable or disable loudness independently of room correction |
| `dsp <profile>` | Select an exclusive named profile (e.g. `dsp room`, `dsp loudness`, `dsp room+loudness`) |
| `quit` | Shut down both controller and renderer and release audio |

Automatic queue updates print only a short summary; use `queue`, `qobuz queue` or
`titles` for track details.

The facade requires a confirmed locally active Loudness renderer before sending
Qobuz transport, rechecking ownership under the upstream send lock.
Confirm the configured renderer (default LOUDNESS) is selected in the Qobuz app; selection changes are
asynchronous.

### Live ALSA capture inputs

Named capture inputs use PyAV/FFmpeg to read PCM from ALSA into Loudness's
shared PCM, DSP and spectrum pipeline. Stop other applications using the
capture or playback hardware before starting Loudness.

```sh
mkdir -p config
cp -n config.example/capture.yaml config/capture.yaml
arecord -l
```

Each key in the `devices` mapping is a lowercase command ID. Only one input
can be active at a time. The FM-1 example uses stereo 16-bit 44.1 kHz PCM:

```yaml
devices:
  fm1:
    name: "fm1"
    capture_device: "hw:FM1,0"
    sample_rate: 44100
    channels: 2
    format: S16_LE
    latency_us: 20000
    gain_db: 0.0
```

Existing `backend: pyav` settings are still accepted; the field can be
omitted. The former `backend: alsaloop` and softvol path have been removed:
delete that setting or change it to `pyav`. Capture currently supports
S16_LE mono or stereo.

The playback device is the usual Loudness output (or `--device`).
The loader automatically looks for `capture.yaml` beside the ALSA config
(normally `config/capture.yaml`). If absent, capture is disabled.
Use `--capture-config /path/to/capture.yaml` for a different file.

Type `device` to list inputs; `device fm1` selects the FM-1. Pause closes the
input; play reopens it. Source changes and shutdown release the capture before
the next source opens the PCM output. The device name and input sample rate /
bit depth appear in the live display. Play/pause, DSP and spectrum analysis
are supported; seeking is not.

PCM is aggregated into `latency_us`-sized blocks. Optional input gain
(`gain_db`, -24 to +6 dB in 0.1 dB steps) is applied before DSP; at zero gain
the captured samples pass unchanged to the shared output. Positive gain can
clip, so allow headroom. Edit the YAML and restart to change gain.

PyAV uses the system ALSA configuration if no ALSA override is set.
Independent capture and playback clock drift is not corrected; long sessions
may underrun or overrun, and blocking device reads can delay cancellation.
If capture fails, inspect `logs tail` and retry with `play`.

### Radio and source switching

The following presets are preconfigured and editable in `config/radio.yaml`.

To try a stream directly, enter `radio https://example.org/Stream.flac` at
the Loudness prompt (replace with a real stream URL). The URL is case-sensitive
and uses the existing radio reconnect and DSP handling. No preset is created
until you explicitly save it. Pause/play works as usual; next/previous are
disabled until the stream is saved or a preset is selected.

Use `radio save myradio My Radio Station` to append the selected runtime
stream to the active local radio configuration without interrupting playback.
The ID must be unique; the optional name defaults to the stream hostname.
Existing entries and comments are preserved for block-style YAML. The preset
then appears in the radio list and next/previous cycling. The tracked example
configuration is not writable through this command; use the normal launcher
or supply a local file with `--radio`. Edit that file to add artwork or a
station-specific buffer or read timeout.

| ID | Station |
| --- | --- |
| `lounge` | Pure Lounge |
| `salad` | SomaFM Groove Salad |
| `radiotrance` | Radio Club 80 Trance |
| `lapfox` | LapFox Radio |
| `bfm` | 95bFM Auckland |
| `isekoi` | ISEKOI Radio — Chill Zone |
| `nts1` | NTS 1 |
| `nts2` | NTS 2 |

The example includes raster station logos. An optional `image_url` is a direct
HTTP(S) PNG/JPEG or other Pillow-supported raster image URL, not a web page or
SVG. Omit it, set it to `null`, or use an empty string for no artwork. The same
crop-to-fill display as Qobuz applies, so parts of a square logo may be cropped.
Both NTS channels use the shared NTS logo; their stream URLs are from
[NTS support](https://ntslive.freshdesk.com/support/solutions/articles/77000587257-tunein).
Logo sources: Audiophile.fm (Pure Lounge and Radio Club 80), SomaFM and LapFox
Radio (official sites), radio.net (95bFM), TuneIn (ISEKOI), and Wikimedia Commons
(NTS). Remote images may change or become unavailable.

#### Optional radio buffering

Radio presets can opt into a decoded PCM buffer with `buffer_seconds` (0–60
seconds). For example, add this field under the existing `stations.salad` entry
in your local `config/radio.yaml`:

```yaml
    buffer_seconds: 10
```

Groove Salad uses 10 seconds in the example because its HLS FLAC stream can
stall while fetching segments. Playback waits for the buffer to fill (or the
stream to end), then decoding and PCM output run concurrently. The buffer is
bounded by the configured duration plus at most one decoder block; it does not
resample, alter samples, insert silence or change DSP. If the buffer runs empty,
Loudness logs starvation and resumes as soon as the next block arrives. ALSA
underruns are logged separately. Pausing or changing sources discards the buffer.

Omitting the field or setting it to zero keeps the original direct decoder-to-PCM
path: no application FIFO, prebuffering or additional producer task. Qobuz and
all other example radio presets use this direct path. Only the opt-in radio
presets incur the extra startup/live latency and memory cost (about 1.8 MB for
10 seconds of 44.1 kHz stereo 16-bit PCM).

#### Optional radio read timeout

A station may also set `read_timeout_seconds` (1–60 seconds, default 3) in
`config/radio.yaml`. For example, under a station's existing entry:

```yaml
    buffer_seconds: 20
    read_timeout_seconds: 30
```

This passes a longer read timeout to PyAV for that station, with or without
PCM buffering. The open timeout remains eight seconds. Brief network stalls
may be absorbed by the PCM buffer instead of immediately triggering a reconnect.
A timeout cannot fix a server that closes the stream or returns an I/O error.
A blocked native read can also delay pause or source switching until it returns;
use the smallest timeout that is reliable. Other radio presets, unsaved runtime
URLs and Qobuz retain their existing timeouts. Restart to load YAML changes.

Existing local configuration is **not** overwritten by a Git pull or launcher.
From the repository root, preview and then apply the optional migration:

```sh
uv run python scripts/update_radio_presets.py
uv run python scripts/update_radio_presets.py --apply
```

The migration adds artwork only to existing preset IDs whose stream URL matches
the example and whose `image_url` key is absent. It appends missing NTS presets
without changing existing names, URLs, order, custom stations or explicit artwork
settings. It does not re-add deleted non-NTS presets. Applying creates a unique
byte-for-byte `config/radio.yaml.bak` backup (numbered if needed), writes YAML
atomically, and may reformat YAML or remove comments from the updated file. It
does nothing when already up to date. Restart Loudness to see the changes.
Pass a different YAML path as a positional argument if needed.

Switching to radio stops Qobuz playback but keeps the Connect sessions and
queue visibility. Pressing Play in the Qobuz app can reclaim the audio output
when Loudness is the active renderer, including after app reconnect or
renderer reselection. The source manager checks the current ownership
generation and source epoch and waits for radio to release ALSA. Playback
directed at another device does not take over. The protocol does not distinguish
an intentional PLAYING command from a restored PLAYING snapshot, so a reconnect
that restores active playback on Loudness may also reclaim the source.

When radio is selected, Loudness logs renderer ownership resets, activation,
incoming SET_STATE intent and takeover rejections at DEBUG. If takeover
fails, type `logs debug` and optionally `logs qobuz debug` before attempting
Play, then use `source` and `session-check` to capture the surrounding state. A joined controller/queue alone
does not establish that the renderer received a Play command.

### DSP profiles

The supplied configuration starts with room correction enabled and loudness
disabled. The room profile contains the independent left and right REW
peaking filters measured at the centre listening position on 1 January 2027.
These filters are specific to that room and system; remeasure or replace them
for a different installation. The existing tuned loudness shelves are unchanged.

If upgrading an existing installation, `config/dsp.yaml` is not overwritten.
Copy the `room:` profile from [config.example/dsp.yaml](config.example/dsp.yaml)
into the existing `profiles:` mapping, and set the top-level `enabled: true`
and `profile: room`. Preserve your existing loudness and other profiles.

A profile may define a signed integer `volume_adjustment_steps` from −50 to +50.
These are increments from the selected volume controller, not decibels. Enabling
that profile applies its configured offset; disabling DSP means zero. When
room and loudness are both active, their volume offsets are added. Switching
profiles applies only the difference: moving from +3 to −1 sends −4 steps, and
turning DSP off from −1 sends +1. If no selected volume backend is available,
DSP still changes and the command reports that the volume adjustment was not
applied. While DSP is active, controller availability changes trigger
reconciliation: the old backend's offset is removed before the new backend gets
the active profile's offset. If the old backend is unavailable, the new offset
is held back to avoid double adjustment; it can be reconciled when the old
backend is available again. The IR-Droid amplifier backend is available when enabled in
`config/infrared.yaml`; Qobuz volume remains fixed in this build.

```yaml
enabled: true
profile: room
profiles:
  loudness:
    volume_adjustment_steps: 1
    preamp_db: -6.0
    filters:
      - type: low_shelf
        frequency_hz: 160
        gain_db: 6.0
        slope: 0.5
      - type: high_shelf
        frequency_hz: 3500
        gain_db: 1.0
        slope: 0.5
  room:
    volume_adjustment_steps: 0
    preamp_db: 0.0
    filters: []
    left:
      gain_db: 0.0
      filters:
        - {type: peak, frequency_hz: 193.0, gain_db: -4.2, q: 5.000}
        - {type: peak, frequency_hz: 233.0, gain_db: -4.4, q: 5.000}
        - {type: peak, frequency_hz: 314.0, gain_db: -4.1, q: 5.000}
        - {type: peak, frequency_hz: 387.0, gain_db: -4.5, q: 5.000}
    right:
      gain_db: 0.0
      filters:
        - {type: peak, frequency_hz: 132.5, gain_db: -9.5, q: 3.340}
        - {type: peak, frequency_hz: 247.0, gain_db: -3.8, q: 4.775}
        - {type: peak, frequency_hz: 319.0, gain_db: -3.3, q: 4.998}
        - {type: peak, frequency_hz: 465.0, gain_db: -2.2, q: 4.974}
```

A profile can define common `filters`, plus optional `left` and `right` mappings with
their own `filters` and `gain_db` channel trims (default 0 dB, range −24 to
+24 dB). Channel-specific processing applies only to stereo PCM; for other
channel counts it is skipped with a warning, and common processing remains
active. When both `room` and `loudness` are configured, the engine derives
`room+loudness` automatically with summed preamps, summed channel gains and
cascaded filters. Do not define that derived profile separately.

Additional profiles can cascade multiple `low_shelf`, `high_shelf` and
`peak` filters (peaks accept `q`, shelves accept `slope`). Coefficients are
computed at the source sample rate; frequency must be below Nyquist. The
DSP stage applies the preamp and common SOS filters, then independent stereo
channel filters and trims, all in float64. It rounds and saturates to signed
32-bit PCM only once, and preserves filter history across compatible gapless
joins.
The 32-bit output retains sub-16-bit precision from the preamp and EQ rather
than quantizing back to the original source depth. No dither is applied.
Use sufficient negative preamp to limit clipping. The supplied room profile
has cuts only and zero preamp attenuation; its transients may still clip.
The combined profile retains the loudness profile's −6 dB preamp. The shared
DSP stage detects sample clipping immediately before integer saturation and records a WARNING with profile, rate, clipped sample count and
pre-clamp peak in dBFS. The first event is immediate; repeated overflows are
aggregated at five-second intervals and pending counts are flushed on DSP
profile changes or PCM close. This is sample-peak monitoring, not intersample
true-peak, source/mastering clipping or analogue overload detection. Monitoring
runs only when DSP processes samples, including fades; bypass is unchanged.

Changing profiles or enabling/disabling DSP crossfades over 20 ms without
changing the PCM rate or format. The fully bypassed path forwards existing
S32 bytes unchanged or left-aligns narrower samples by zero-padding, without
importing NumPy/SciPy or running filters. The first activation can take longer
while the libraries load. A new PCM handle resets filter state.
The profiles apply equally to radio, Qobuz and PCM capture. Use
`dsp loudness on` to add loudness to the room correction and
`dsp loudness off` to remove it without disabling room correction.
`dsp room on` and `dsp room off` independently control room correction.
The original `dsp <profile>` command still selects an exclusive profile;
`dsp loudness` selects loudness alone. Use `dsp off` for sample-exact
bypass and `dsp status` to show the active profile. Runtime changes do not
rewrite configuration; `profile` selects the default profile at startup and
`enabled: true` activates it immediately.

### Logging and diagnostics

Loudness and the Qobuz proxy dependency use Python's standard logging,
with one output policy. No upstream logging monkey patches are needed.
Each line includes a local timestamp (milliseconds), logger name and level.

| Level | Meaning |
| --- | --- |
| DEBUG | Protocol and ownership events, queue changes, gapless preparation and other investigation details |
| INFO | Startup, source/track changes, PCM format, connections and normal operation |
| WARNING | Recoverable problems, buffer starvation, ALSA underruns, DSP clipping, unavailable optional hardware |
| ERROR | Failed playback, unrecoverable operations and startup errors |

The console normally shows INFO and above; the diagnostic file independently
retains WARNING and above. ANSI colours distinguish DEBUG (grey), INFO (cyan),
WARNING (yellow) and ERROR (red) on terminals. Non-terminal output is plain by
default. In an interactive session, type:

| Command | Effect |
| --- | --- |
| `logs` | Show current console, Qobuz and file thresholds |
| `logs debug` / `logs info` / `logs warning` / `logs error` | Set general live console verbosity |
| `logs qobuz debug` | Enable Qobuz proxy debug messages independently |
| `logs qobuz warning` | Restore quiet Qobuz output |
| `logs file debug` / `logs file warning` | Change persistent logging for all components until restart |
| `logs off` / `logs on` | Mute or restore live logging; command replies and file logging continue |
| `logs tail` / `logs tail 100` | Display the last 30 or 100 lines of the current diagnostic file |

Changes made via console commands last until restart. Change
[`config/logging.yaml`](config.example/logging.yaml) for persistent defaults.
The launcher creates this file only if missing, without overwriting your existing
settings. `console.colour` accepts `auto`, `always`, or `never`; auto respects
`NO_COLOR` and dumb terminals. The `loggers` mapping overrides the general
console threshold for dotted logger namespaces; the most specific wins.
For example, Qobuz proxy, aiohttp, PyAV's `libav` logger and websockets
default to WARNING. The file threshold is independent of console overrides.
CRITICAL records are displayed as ERROR. Native library output written directly
to stderr rather than through Python logging is not intercepted.

The default file is
`${XDG_STATE_HOME:-$HOME/.local/state}/loudness/diagnostics.log`,
rotated at 1 MiB with three backups and private permissions. Existing
`errors.log` files are left intact. Known sensitive URL, credential and
upstream response patterns are redacted; raw WebSocket wire diagnostics
are omitted. Keep logs private, since arbitrary third-party messages
may still contain sensitive details.

```sh
tail -F "${XDG_STATE_HOME:-$HOME/.local/state}/loudness/diagnostics.log"
grep 'DSP clipping' "${XDG_STATE_HOME:-$HOME/.local/state}/loudness/diagnostics.log"
```

### Gapless playback

Qobuz Connect supplies the next item when available. Loudness starts decoding
within the last six seconds of the current track (immediately if duration is
unknown), retains about half a second of PCM and invalidates the preview if
the queue changes. At decoder EOF, a ready next track with the same decoded
rate, channel count and container format continues on the open ALSA handle
without padding or crossfading audio between tracks.

Missing, late, failed or incompatible next-track preparations fall back to
normal track completion and may leave a gap. Manual skips interrupt playback.
The track title can lead the actual audible transition by the buffered ALSA
audio. Pause closes the device; seek and resume trim samples after seeking,
with a decode-from-start fallback when necessary. Backend seeks preserve
upstream's one-second end-of-track margin when duration is known, including
the direct handoff path. A failed seek reports an error to Qobuz and records
the target and reported duration without the streaming URL. Initial 401/403
failures request one fresh signed URL.

## Repository guide

| Path | Responsibility |
| --- | --- |
| [`main.py`](main.py) | Application lifecycle and console supervision |
| [`qobuz.py`](qobuz.py) | Upstream renderer integration, Qobuz source, runtime adapters |
| [`controller.py`](controller.py) | Qobuz controller protocol and queue mirror (no socket ownership) |
| [`dual_role.py`](dual_role.py) | Shared-session WebSocket adapter and controller service |
| [`sources.py`](sources.py) | Active source management and radio presets |
| [`capture.py`](capture.py) | Named capture configuration and validation |
| [`control_model.py`](control_model.py), [`player_control.py`](player_control.py) | Source contracts, adapters, state, commands and subscriptions |
| [`console.py`](console.py) | Terminal endpoint using the common player interface |
| [`audio/player.py`](audio/player.py) | Resource playback, timing, cancellation and gapless preparation |
| [`audio/pyav_decoder.py`](audio/pyav_decoder.py) | PyAV resource decoding and sample extraction |
| [`audio/pcm.py`](audio/pcm.py) | Native ALSA output and format handling |
| [`audio/dsp.py`](audio/dsp.py), [`audio/eq.py`](audio/eq.py) | Configurable DSP output stage and biquads |
| [`docs/`](docs/) | Architectural decisions and individual experiments |
| [`config.example/`](config.example/) | Version-controlled settings templates |
| `config/` | Local settings (ignored by Git) |
| [`tests/`](tests/) | Automated tests and test-only fixtures |

The [experiments](docs/experiments.md) are recorded for history; their
standalone launchers have been retired. The silent fake renderer is retained
only in test fixtures. To compare the reference FLAC decoder, use
`LOUDNESS_DECODER=flac sh mvp.sh`.

## Validation and known limitations

Run `uv run python -m unittest -v`. As of the current DSP MVP, the suite
covers the upstream handoff, controller protocol, reconnect,
queue updates, source takeover, radio codecs, decoder/ALSA sample integrity,
seeking, gapless joins, fixed volume and DSP responses and bypass. Tests
use simulated servers and a private virtual ALSA file output; no Qobuz account
or physical DAC is required. Byte comparisons cover 16/24-bit FLAC at
44.1, 48, 88.2, 96, 176.4 and 192 kHz.

Further live checks are necessary for long-running controller sessions, takeover
after reconnection, all radio station formats, DSP cost and toggle behaviour
on the Pi. The user verified the batch dual-role approach in the standalone
experiment, including app controls, controller controls, and app disconnect/reconnect;
the user also confirmed the integrated validation passed.
Qobuz queue mirrors require confirmed versions and item IDs for navigation;
repeat/autoplay-specific skips are not implemented. Radio streams are not
seekable; recovery from a failed stream requires play or selecting the preset
again. Blocking native calls can delay source switching until they return.
The integrated MVP requires S32_LE hardware support at each native sample
rate. Unsupported formats fail rather than introducing software resampling.
The DAC's effective precision remains a hardware property.

The reference decoder, PCM writer and original shelf EQ implementation are
adapted from [djcult/qobuz-proxy](https://github.com/djcult/qobuz-proxy) under
the [MIT licence](audio/LICENSE).

### Experimental artwork spectrum

Set `display_mode: spectrum` in `config/streamdeck.yaml` and restart with `--streamdeck`. Five logarithmic bands reveal artwork bottom-up, with continuous intensity and no text. Defaults: 80% resting shade, 40 FPS, 15 ms attack, 100 ms decay. The post-DSP PCM tap uses a bounded worker queue and ALSA delay estimates; no audio samples are modified. Analysis uses overlapping ~100 ms windows at 10 ms hops. USB throughput and visual synchronisation require hardware testing. Set `display_mode: now_playing` to revert.

During playback, the bottom-right Stream Deck key or `display` (or `display toggle`) cycles now_playing → spectrum_title → spectrum → spectrum_colour → now_playing. `display <mode>` selects directly. The bottom-right key uses the same disappearing icon and configurable fade as the transport keys. The YAML display_mode sets startup mode; live changes are not persisted. The PCM observer remains active in all four modes when Stream Deck is enabled so switching does not interrupt playback.

The Stream Deck startup splash uses `assets/loudness.png` on a black gap-aware canvas, without cropping, title overlay or spectrum shading. It remains until the first track or radio station snapshot. If the asset is missing, the startup canvas is black.

The `spectrum_colour` mode uses solid column colours instead of artwork, with the same FFT levels, brightness mapping and timing. Set `spectrum_colours: ["#FF3030", "#FF9900", "#EEDD00", "#26DF70", "#329AFF"]` in `config/streamdeck.yaml` to customise the five bands (low to high). Existing configurations use these defaults.

### Interactive console shortcuts

- `logs loudness warning` is an alias for `logs warning` (general console threshold).
- `clear` clears the visible terminal screen and redraws the prompt and playback timeline. Persistent diagnostic logs are not deleted.
- Live radio shows the rolling encoded audio payload bitrate in kbps instead of elapsed time. It averages about five seconds of audio (not the network transfer rate or decoded PCM bitrate). A reported nominal bitrate is prefixed with `~` until enough audio has been measured; `— kbps` means unavailable. Qobuz retains the elapsed/remaining timeline.
