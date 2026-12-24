# Loudness

![LOUDNESS logo](assets/loudness.png)
![FORK ME logo](assets/fork-me.png)

Loudness is a native audio player for the Raspberry Pi. It brings Qobuz Connect,
internet radio and, eventually, local music together through one PCM playback
architecture. It aims to preserve the audio signal by default while allowing
optional DSP and flexible control surfaces.

**Development status:** working multi-source MVP. Qobuz playback, the shared-session
controller, gapless playback and radio switching have been tried on the Pi.
The console and a Stream Deck endpoint are available on the development branch.
IR-Droid volume sending is optional; IR receiving, local music playback and
external controller APIs remain future work. An internal
unified player control/state interface is implemented.

## Architecture

One Python process supervises the Qobuz renderer/controller session
and local source selection. Qobuz Connect owns the cloud playback queue; Loudness
owns its local audio output. Radio currently uses a local list of station presets.

```mermaid
flowchart TD
    UI["Console (implemented)"] --> O["PlayerController"]
    O --> QA["QobuzMediaSource"]
    QA --> R["qobuz-proxy renderer + controller adapter"]
    R <-->|"One WebSocket · both roles"| Cloud["Qobuz Connect"]
    R --> Q["Qobuz source adapter"]
    O --> Radio["RadioMediaSource"]
    O --> S["Source manager"]
    Q --> S["Source manager"]
    Radio --> S
    S --> P["AudioPlayer"]
```

The source manager controls access to one physical ALSA output. Qobuz and radio
have their own decoder sessions and source state, with the shared playback
implementation and DSP/output stage.

```mermaid
flowchart LR
    URI["PlayableResource (URI)"] --> D["PyAV decoder"]
    D --> PCM["Native PCM"]
    PCM --> EQ["Optional DSP (bypass by default)"]
    EQ --> A["ALSA hw device (S32_LE)"]
```

### Design principles

| Principle | Consequence |
| --- | --- |
| Loudness owns the application | It starts and supervises upstream components as a Python library. Source policy, audio playback and DSP live in Loudness. |
| Use qobuz-proxy as a dependency | Reuse its Connect renderer, authentication, discovery, metadata and protocol machinery. Maintain the integration boundary and pin the tested upstream version. |
| Separate control from rendering | Logical renderer and controller roles share one Qobuz connection; observe the authoritative queue and request transport changes through the controller role. |
| One resource boundary | Sources supply a URI, metadata and capabilities through `PlayableResource`. Decoding stays within the audio layer. |
| Own the PCM pipeline | Use PyAV to decode and our own ALSA writer to control clocking, backpressure, exclusive device access and gapless handoff. |
| Preserve the signal by default | Integer FLAC sample values are preserved exactly with DSP bypassed, using lossless left-alignment in S32_LE. Preserve native rate and channel count without software resampling or digital volume attenuation. |
| DSP is optional and source-independent | Profiles apply after decoding and before ALSA. Fully disabled DSP forwards S32 samples unchanged and losslessly pads narrower samples without floating-point processing. |
| Model source ownership explicitly | A single active source may play. Source switches release the previous decoder and ALSA access before starting another. |
| Keep endpoints independent | The eventual Stream Deck, IR receiver and web UI should send common transport intents and consume player state through a consistent interface. |
| Validate through small experiments | Establish live behaviour and test invariants before committing to a larger application structure. |

### How we use qobuz-proxy

[Upstream qobuz-proxy](https://github.com/leolobato/qobuz-proxy) is pinned to
commit `9d04c29dd658df045d231fbf3a05325af14713cf` (1.9.0) in
[`pyproject.toml`](pyproject.toml). Loudness instantiates the upstream
`QobuzProxy` application inside its own process.

- **Renderer:** upstream handles login, discovery, Connect sessions, quality
  negotiation, streaming URL resolution and renewal, commands and listening
  reports. The Loudness backend adapter receives the resolved resource and
  delegates playback to our audio layer.
- **Controller:** append a controller registration to the upstream initial renderer
  join batch using the same advertised device information. Observe controller
  responses on the renderer receive loop; send requests using the upstream
  codec, message sequence and send lock. There is one visible device, one
  WebSocket and one token. Qobuz remains authoritative for its queue and state.
- **Lifecycle:** upstream handles authentication, activation, reconnect, token
  renewal and shutdown. Each connection has a fresh queue mirror. Never replay
  stale transport requests; hide the mirror on disconnect or logout. A rejected
  controller join leaves upstream renderer dispatch enabled.


The dependency's source is unmodified. Version-sensitive integration points
include a scoped runtime replacement of the speaker's backend factory, a
scoped command-handler adapter for source takeover, a scoped WebSocket manager
substitution and temporary join-encoder wrapper, and access to internal
authentication, speaker and protocol attributes. The replacements are restored
on exit. The upstream pin and regression tests make these integration points
explicit. Review them and rerun tests before upgrading the pin.

### Why PyAV and our own ALSA playback?

PyAV exposes FFmpeg decoding through Python and supports FLAC, MP3, Ogg and
other formats through the same interface for HTTP streams and files. It handles
container parsing, codec decoding and seeking, leaving Loudness in control of
PCM samples. MPV was considered as an alternative player/decoder. Driving
ALSA directly keeps the DSP, future spectrum taps, sample timing and source
handover in our application.

`audio/pyav_decoder.py` confines PyAV types to the decoder. Qobuz supplies a
resolved URL, radio supplies a configured stream URL, and both use
`audio/player.py`. Native calls run in worker threads. Blocking ALSA writes
provide backpressure before the next PCM block is decoded. Cancellation waits
for an in-flight native call to finish before closing its handle.

For lossless FLAC in bypass, the audio path preserves the native samples.
The integrated MVP always opens the ALSA hardware endpoint in S32_LE.
16-bit PCM is left-aligned with 16 zero low bits, and packed 24-bit PCM with
eight zero low bits. PyAV already left-aligns 24-bit FLAC in S32, so those
bytes pass through unchanged. This preserves sample values exactly while
allowing DSP to be toggled without reopening ALSA. The decoder log reports the input container, not the hardware output
width. Lossy codecs may require sample format conversion.
There is no software mixer, resampling or normal volume adjustment. Playback
position is estimated from frames written minus ALSA delay.

We retain the previous FLAC subprocess decoder solely as a reference and
diagnostic option. PyAV is the default, and radio always uses PyAV.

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

| Area | Current status |
| --- | --- |
| Qobuz renderer | Native playback, pause, seek, skip and signed URL renewal. Tested on the Pi. |
| Qobuz controller | Full main queue visibility, live reorder synchronisation, track metadata and play/pause/next/previous. Tested with the official app. |
| Integrated lifecycle | One launcher, identity, token and WebSocket; upstream reconnect and shutdown. Exercise integrated reconnect and account changes over time. |
| Gapless | Compatible tracks share the open ALSA handle; live playback and byte comparisons validated. Continue testing unusual albums and queue edits. |
| Radio | Eight configurable presets; selectable live source. Manual switching and initial automatic takeover tested. |
| DSP | Native-rate shelf and peak filters, profile selection, preamp and live fades. Automated frequency-response and PCM tests passed; confirm Pi performance and listening behaviour. |
| Local files | PyAV file decoding and seeking tested. A browsable local source, its own queue and controller are still to be implemented. |
| Unified state and events | Internal Python facade, source adapters, capability-aware commands, immutable snapshots and latest-state subscriptions implemented. |
| Control endpoints | Console, Stream Deck display and hidden transport controls implemented. Optional IR-Droid amplifier volume sending is integrated; IR receiving and web/API endpoints remain future work. |
| Audio observers | Planned. Add non-blocking PCM observation for spectrum visualisation, without degrading the playback path. |
| Deployment | Main branch and MVP launcher. Service configuration, packaging, long-running resilience and observability remain. |

The internal control boundary allows hardware and UI endpoints to work
consistently across sources. The optional IR-Droid transmitter is an amplifier
volume backend; a future IR receiver will be a separate input controller. They
can share hardware while remaining separate interfaces. The volume router chooses an available
Qobuz or amplifier backend according to the configured target. Volume routing
does not depend on the active playback source.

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

For a quieter console, use `sh mvp.sh --quiet-qobuz`. This hides upstream
qobuz-proxy debug and informational logs while preserving its warnings and
errors and Loudness's own logs and console messages. Combine it with a device
override using `sh mvp.sh hw:USB,0 --quiet-qobuz` or
`sh mvp.sh --quiet-qobuz --device hw:USB,0`. Without the flag, the configured log level is unchanged.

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
sh mvp.sh --quiet-qobuz --streamdeck
```

It reads the common PlayerController state subscription. Album artwork is
cropped to fill the complete gap-aware 5×3 canvas; the upper two rows are dimmed
by 65% by default, while the bottom row retains normal artwork brightness with bold uppercase
track title with a thin black outline on the same virtual canvas (30-pixel
physical key gaps are omitted from both artwork and text). Japanese/CJK track
titles use Noto Sans CJK JP Bold when installed; Latin titles retain DejaVu
Sans Bold. Short titles are static, longer titles
scroll continuously with a pause at the start and end. The top-left key
toggles play/pause and the next key skips forward. The two outer-right keys
send volume down/up to the selected volume backend when one is available; the
centre key stays unused. A translucent action icon appears only while a key is
held, leaving the idle display clean. Artist, album and technical metadata are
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
| `config/radio.yaml` ([example](config.example/radio.yaml)) | Radio station IDs, names, stream URLs, optional image URLs and order |
| `config/streamdeck.yaml` ([example](config.example/streamdeck.yaml)) | Display, spectrum and volume routing settings |
| `config/dsp.yaml` ([example](config.example/dsp.yaml)) | DSP profiles, volume step offsets and enabled-by-default flag |
| `config/infrared.yaml` ([example](config.example/infrared.yaml)) | Optional IR-Droid transmitter device and RC-5 volume codes |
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
| `qobuz` | Stop radio and re-enable Qobuz playback |
| `play` / `pause` | Play/pause the active source (radio pause stops the stream; play reopens it) |
| `next` / `prev` | Navigate the Qobuz queue or cycle radio presets |
| `queue` | Display the active source queue (Qobuz tracks or radio presets) |
| `qobuz queue` | Inspect Qobuz queue when the shared session remains connected |
| `seek <ms>` | Request a Qobuz seek in milliseconds; radio rejects seeking. Live Connect seek validation pending. |
| `titles` | Resolve titles and artists for the first 30 queue rows; retry missing titles by repeating |
| `refresh` | Request fresh Qobuz queue and renderer state |
| `session-check` | Confirm the shared session and renderer activation without printing identifiers |
| `dsp` | Display DSP state and available profiles |
| `dsp off` | Disable DSP (bit-perfect bypass) |
| `dsp <profile>` | Select and enable a named DSP profile (e.g. `dsp loudness`) |
| `quit` | Shut down both controller and renderer and release audio |

Automatic queue updates print only a short summary; use `queue`, `qobuz queue` or
`titles` for track details.

The facade requires a confirmed locally active Loudness renderer before sending
Qobuz transport, rechecking ownership under the upstream send lock.
Confirm the configured renderer (default LOUDNESS) is selected in the Qobuz app; selection changes are
asynchronous.

### Radio and source switching

The following presets are preconfigured and editable in `config/radio.yaml`.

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
incoming SET_STATE intent and takeover rejections at INFO, even with
`--quiet-qobuz`. If takeover fails, use `source` and `session-check` and
capture those logs around the attempted Play. A joined controller/queue alone
does not establish that the renderer received a Play command.

### DSP profiles

The default is bit-perfect bypass. The supplied loudness filter is the current tuned profile.

A profile may define a signed integer `volume_adjustment_steps` from −50 to +50.
These are increments from the selected volume controller, not decibels. Enabling
that profile applies its configured offset; disabling DSP means zero. Switching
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
enabled: false
profile: loudness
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
```

Additional profiles can cascade multiple `low_shelf`, `high_shelf` and
`peak` filters (peaks accept `q`, shelves accept `slope`). Coefficients are
computed at the source sample rate; frequency must be below Nyquist. The
DSP stage performs float64 SOS filtering, rounds and saturates to signed
32-bit PCM, and preserves filter history across compatible gapless joins.
The 32-bit output retains sub-16-bit precision from the preamp and EQ rather
than quantizing back to the original source depth. No dither is applied.
Use sufficient negative preamp to limit clipping. Peak transients may still
clip. The shared DSP stage detects sample clipping immediately before integer
saturation and records an ERROR with profile, rate, clipped sample count and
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
The profile applies equally to radio and Qobuz. Use `dsp loudness` to enable
it, `dsp off` to bypass and `dsp` to show status. Runtime changes do not rewrite
configuration; `profile` selects the default profile at startup and
`enabled: true` activates it immediately.

### Error log

Every component can publish via Python's standard `logging.getLogger(__name__).error(...)`.
ERROR and CRITICAL events reaching the root logger are printed as usual and
persisted to `${XDG_STATE_HOME:-$HOME/.local/state}/loudness/errors.log`.
The file rotates at 1 MiB with three backups and private permissions. Keep
it private as third-party error messages can contain diagnostic details.

```sh
tail -F "${XDG_STATE_HOME:-$HOME/.local/state}/loudness/errors.log"
grep 'DSP clipping' "${XDG_STATE_HOME:-$HOME/.local/state}/loudness/errors.log"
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

During playback, `display` (or `display toggle`) cycles now_playing → spectrum_title → spectrum → now_playing. `display <mode>` selects directly. The YAML display_mode sets startup mode; live changes are not persisted. The PCM observer remains active in all three modes when Stream Deck is enabled so switching does not interrupt playback.

The Stream Deck startup splash uses `assets/loudness.png` on a black gap-aware canvas, without cropping, title overlay or spectrum shading. It remains until the first track or radio station snapshot. If the asset is missing, the startup canvas is black.
