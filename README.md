# Loudness

Loudness is a native audio player for the Raspberry Pi. It brings Qobuz Connect,
internet radio and, eventually, local music together through one PCM playback
architecture. It aims to preserve the audio signal by default while allowing
optional DSP and flexible control surfaces.

**Development status:** working multi-source MVP. Qobuz playback, the independent
controller, gapless playback and radio switching have been tried on the Pi.
The console is the current control endpoint. Local music playback, Stream Deck,
infrared control and external controller APIs are future work. An internal
unified player control/state interface is implemented.

## Architecture

One Python process supervises the Qobuz renderer, the independent Qobuz controller
and local source selection. Qobuz Connect owns the cloud playback queue; Loudness
owns its local audio output. Radio currently uses a local list of station presets.

```mermaid
flowchart TD
    UI["Console (implemented)"] --> O["PlayerController"]
    O --> QA["QobuzMediaSource"]
    QA --> C["Qobuz controller"]
    C <-->|"Controller WebSocket"| Cloud["Qobuz Connect"]
    Cloud <-->|"Renderer WebSocket"| R["qobuz-proxy renderer"]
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
| Separate control from rendering | The independent controller speaks directly to Qobuz Connect, observes the authoritative queue and requests transport changes. |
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
- **Controller:** Loudness instantiates a separate API client and WebSocket,
  reusing upstream protobuf classes and protocol framing. It reads the full
  Connect queue, fetches titles using the authenticated account and sends
  transport commands to the active renderer through Qobuz Connect. The cloud
  remains authoritative for Qobuz queue order and playback state.
- **Lifecycle:** the controller uses the renderer application's validated
  account credentials but obtains its own WebSocket token and session state.
  Controller disconnects, reconnects and expiry are supervised independently
  of audio playback.

The dependency's source is unmodified. Version-sensitive integration points
include a scoped runtime replacement of the speaker's backend factory, a
scoped command-handler adapter for source takeover, and access to internal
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
allowing DSP to be toggled without reopening ALSA. The standalone reference
renderer continues to use its original native format (S16_LE for 16-bit
PCM). The decoder log reports the input container, not the hardware output
width. Lossy codecs may require sample format conversion.
There is no software mixer, resampling or normal volume adjustment. Playback
position is estimated from frames written minus ALSA delay.

We retain the previous FLAC subprocess decoder solely as a reference and
diagnostic option. PyAV is the default, and radio always uses PyAV.

### Design decisions

| ADR | Decision | Status |
| --- | --- | --- |
| [001](docs/adr-001.md) | URI resource boundary, PyAV and native ALSA | Implemented |
| [002](docs/adr-002.md) | Hybrid queue ownership and independent renderer/controller | Implemented |
| [003](docs/adr-003.md) | Source ownership and exclusive audio output | Implemented; ongoing takeover testing |
| [004](docs/adr-004.md) | Optional shared DSP profiles | Implemented; automated validation complete |
| [005](docs/adr-005.md) | Unified in-process player control and state | Implemented; live validation pending |

## Implementation and roadmap

| Area | Current status |
| --- | --- |
| Qobuz renderer | Native playback, pause, seek, skip and signed URL renewal. Tested on the Pi. |
| Qobuz controller | Full main queue visibility, live reorder synchronisation, track metadata and play/pause/next/previous. Tested with the official app. |
| Integrated lifecycle | One launcher, shared identity, separate tokens, controller reconnect and shutdown. Working integrated MVP; exercise reconnect and account changes over time. |
| Gapless | Compatible tracks share the open ALSA handle; live playback and byte comparisons validated. Continue testing unusual albums and queue edits. |
| Radio | Six configurable presets; selectable live source. Manual switching and initial automatic takeover tested. |
| DSP | Native-rate shelf and peak filters, profile selection, preamp and live fades. Automated frequency-response and PCM tests passed; confirm Pi performance and listening behaviour. |
| Local files | PyAV file decoding and seeking tested. A browsable local source, its own queue and controller are still to be implemented. |
| Unified state and events | Internal Python facade, source adapters, capability-aware commands, immutable snapshots and latest-state subscriptions implemented. |
| Control endpoints | Console implemented. Stream Deck, IR receiver and web/API endpoints planned. |
| Audio observers | Planned. Add non-blocking PCM observation for spectrum visualisation, without degrading the playback path. |
| Deployment | Experimental branch and launchers. Service configuration, packaging, long-running resilience and observability remain. |

The internal control boundary allows hardware and UI endpoints to work
consistently across sources. Next, add non-blocking PCM observation for spectrum
analysis and decide how external endpoints connect to the facade.
Separate the Audiolab's external volume control from the digital audio path.
The IR receiver and transmitter can share hardware while fulfilling different
input and output roles.

## Run the MVP

Use Raspberry Pi OS, Git, uv, Python 3.10+ and libasound. The Python dependencies
include PyAV, NumPy and SciPy. The optional FLAC reference decoder and byte-capture
tests require the `flac` command; radio codec fixture tests use `ffmpeg`.

```sh
sudo apt install alsa-utils flac ffmpeg
cd ~/src/loudness
git fetch origin
git switch experiment/dsp
git pull --ff-only
sh mvp.sh
```

For a quieter console, use `sh mvp.sh --quiet-qobuz`. This hides upstream
qobuz-proxy debug and informational logs while preserving its warnings and
errors and Loudness's own logs and console messages. Combine it with a device
override using `sh mvp.sh hw:USB,0 --quiet-qobuz` or
`sh mvp.sh --quiet-qobuz --device hw:USB,0`. The standalone `play.sh` accepts
the same flag. Without the flag, the configured log level is unchanged.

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
In the default mode, the separate **Loudness Controller** may also appear in the device picker;
leave the audio renderer selected.

Qobuz is the selected source at startup. Use the commands below in the same
terminal. `quit` or Ctrl+C stops the application. In a non-interactive terminal
the MVP runs without console input.

### Experimental hidden controller

By default, the independent Qobuz controller advertises its own device and can
appear in the app's device picker. Try the session-scoped alternative with:

```sh
sh mvp.sh --quiet-qobuz --hidden-controller
```

Select **LOUDNESS** in the Qobuz app and start a track. The experimental
controller waits for the local renderer to become active, then uses its own
token and socket to subscribe to the renderer session channel and request the
same UUID in the controller join, omitting device information. The first
experiment (account-channel subscription with explicit join UUID) sent the join
but timed out on the Pi. It does not fall back to advertising a
device. The server must confirm the requested session UUID before the
controller can be used. A deactivated renderer or changed session invalidates
the experimental connection.

Check for the hidden-controller joined message, then try `queue`, `titles`,
`pause`, `play`, `next` and `prev` and reorder tracks in the phone app.
Check the device picker separately; the server may still register a device
or keep an earlier device entry.
The session-channel variant also received a Qobuz protocol error (message
type 1) on the Pi. A rejection now prints the error code and recognised
categories, never the unrestricted server text. No hidden join is confirmed.

Try the second experiment independently:

```sh
sh mvp.sh --quiet-qobuz --minimal-controller
```

It uses the known-working account subscription and advertises only the stable
controller UUID and friendly name, omitting type, brand, model and audio
capabilities. Check whether it joins, whether queue and transport work, and
whether the extra device remains in the picker. This variant is wire-tested
only. The experiment flags are mutually exclusive. Restart without either
flag to restore the known-working mode.

A further [standalone shared-device identity experiment](docs/experiments.md#shared-renderer-identity-experiment)
tests whether the service permits separate renderer and controller connections
to register the same device UUID. A follow-up [single-WebSocket dual-role
experiment](docs/experiments.md#single-websocket-dual-role-experiment) tests
both combined initial join and controller join after renderer activation.
Neither is part of the integrated MVP.

### Configuration

The launcher creates the writable files below from examples only when missing.
Changes to example files do not overwrite the existing user configuration.
Restart the MVP to reload edited YAML.

| File | Description |
| --- | --- |
| `.probe/alsa.yaml` ([example](alsa.example.yaml)) | Single Qobuz speaker, name, UUID, quality, ports and hardware output |
| `.probe/radio.yaml` ([example](radio.example.yaml)) | Radio station IDs, names, URLs and order |
| `.probe/dsp.yaml` ([example](dsp.example.yaml)) | DSP profiles, selected profile and enabled-by-default flag |
| `.probe/controller.yaml` ([example](controller.example.yaml)) | Advertised controller name |
| `.probe/credentials.json` | Cached sign-in managed by qobuz-proxy |

New installations default the renderer name to `LOUDNESS` and the controller
name to `Loudness Controller`. Edit the existing speaker's `name` in
`.probe/alsa.yaml` and `name` in `.probe/controller.yaml` to customise either.
Existing files are not overwritten: to adopt the new renderer default on
an existing installation, edit its name to `LOUDNESS` while retaining the
speaker's persisted `uuid`. The controller UUID continues to be derived using
the original fixed namespace label, independently of its display name.
Restart after changing either name. The app may temporarily cache old names.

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
trusted LAN. The `.probe/` directory is ignored by Git. Use a clean shell
without unrelated production Qobuz configuration overrides.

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
| `qobuz queue` | Inspect account queue even when radio is selected |
| `seek <ms>` | Request a Qobuz seek in milliseconds; radio rejects seeking. Live Connect seek validation pending. |
| `titles` | Resolve titles and artists for the first 30 queue rows; retry missing titles by repeating |
| `refresh` | Request fresh Qobuz queue and renderer state |
| `reconnect` | Close and recreate only the controller connection |
| `session-check` | Compare active renderer and controller session UUIDs without printing either identifier |
| `dsp` | Display DSP state and available profiles |
| `dsp on` / `dsp off` / `dsp toggle` | Enable, bypass or toggle the selected DSP profile |
| `dsp <profile>` | Select and enable a named DSP profile |
| `quit` | Shut down both controller and renderer and release audio |

Qobuz transport commands target the account's active renderer. The integrated
facade requires a locally active Loudness renderer before sending them.
Confirm the configured renderer (default LOUDNESS) is selected in the Qobuz app; selection changes are
asynchronous.

### Radio and source switching

The following presets are preconfigured and editable in `.probe/radio.yaml`.

| ID | Station |
| --- | --- |
| `lounge` | Pure Lounge |
| `salad` | SomaFM Groove Salad |
| `radiotrance` | Radio Club 80 Trance |
| `lapfox` | LapFox Radio |
| `bfm` | 95bFM Auckland |
| `isekoi` | ISEKOI Radio — Chill Zone |

Switching to radio stops Qobuz playback but keeps the Connect sessions and
queue visibility. Pressing Play in the Qobuz app can reclaim the audio output
when Loudness is still the active renderer on the same connection. The
source manager rejects older queued playback events and waits for the old
audio task to release ALSA. A renderer reconnect requires explicit `qobuz`
selection before playing. The protocol does not carry the origin of a
PLAYING instruction, so a late replay on the same connection remains an
edge case for continued live testing.

### DSP profiles

The default is bit-perfect bypass. The supplied loudness filter is the current tuned profile.

```yaml
enabled: false
profile: loudness
profiles:
  loudness:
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
clip.

Changing profiles or enabling/disabling DSP crossfades over 20 ms without
changing the PCM rate or format. The fully bypassed path forwards existing
S32 bytes unchanged or left-aligns narrower samples by zero-padding, without
importing NumPy/SciPy or running filters. The first activation can take longer
while the libraries load. A new PCM handle resets filter state.
The profile applies equally to radio and Qobuz. Runtime toggles do not rewrite
configuration; set `enabled: true` to enable it at startup.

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
with a decode-from-start fallback when necessary. Initial 401/403 failures
request one fresh signed URL.

## Repository guide

| Path | Responsibility |
| --- | --- |
| [`main.py`](main.py) | Application lifecycle, console, controller supervision |
| [`qobuz.py`](qobuz.py) | Upstream renderer integration, Qobuz source, runtime adapters |
| [`controller.py`](controller.py) | Independent Qobuz Connect controller and queue mirror |
| [`sources.py`](sources.py) | Active source management and radio presets |
| [`control_model.py`](control_model.py), [`player_control.py`](player_control.py) | Source contracts, adapters, state, commands and subscriptions |
| [`console.py`](console.py) | Terminal endpoint using the common player interface |
| [`audio/player.py`](audio/player.py) | Resource playback, timing, cancellation and gapless preparation |
| [`audio/pyav_decoder.py`](audio/pyav_decoder.py) | PyAV resource decoding and sample extraction |
| [`audio/pcm.py`](audio/pcm.py) | Native ALSA output and format handling |
| [`audio/dsp.py`](audio/dsp.py), [`audio/eq.py`](audio/eq.py) | Configurable DSP output stage and biquads |
| [`docs/`](docs/) | Architectural decisions and individual experiments |

The [standalone experiments](docs/experiments.md) remain available. Use
`sh play.sh` for the original isolated renderer, `sh controller.sh --device-info`
for the read-only independent controller, or `sh run.sh` for the silent URL
probe. The isolated renderer does not include the integrated DSP or radio stage.
To compare the reference FLAC decoder, use `LOUDNESS_DECODER=flac sh play.sh`.

## Validation and known limitations

Run `uv run python -m unittest -v`. As of the current DSP MVP, the suite
has 63 tests covering the upstream handoff, controller protocol, reconnect,
queue updates, source takeover, radio codecs, decoder/ALSA sample integrity,
seeking, gapless joins, fixed volume and DSP responses and bypass. Tests
use simulated servers and a private virtual ALSA file output; no Qobuz account
or physical DAC is required. Byte comparisons cover 16/24-bit FLAC at
44.1, 48, 88.2, 96, 176.4 and 192 kHz.

Further live checks are necessary for long-running controller sessions, takeover
after reconnection, all radio station formats, DSP cost and toggle behaviour
on the Pi. The normal controller join advertises device information, causing
a second visible device. The opt-in hidden join experiment needs live validation.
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
