# Loudness

## Optional DSP

Run `sh mvp.sh` as before. DSP is disabled by default and the original integer
PCM bytes go directly to ALSA. Type `dsp on` while playing Qobuz or radio
to enable the loudness preset. Type `dsp off` to return to bit-perfect
bypass, `dsp toggle` to switch, and `dsp` to show the selected profile.

The first run copies `dsp.example.yaml` to `.probe/dsp.yaml`. Edit this file
to change or add named profiles, then restart. The original proxy preset has
-5 dB preamp, +4 dB low shelf at 120 Hz and +1 dB high shelf at 3500 Hz,
both slope 0.5. Filters can be cascaded in any order: `low_shelf`,
`high_shelf` (with `slope`), and `peak` (with `q`). Type `dsp <profile>`
to select and enable a named profile. Set `enabled: true` in your configuration
to start with the selected profile enabled.

The stage uses sample-rate-specific biquads, float64 processing and a 20 ms
crossfade when toggling or changing profiles. Output stays at the native
rate and PCM container depth. A new open/seek resets filter state; gapless
joins keep it. No mixer or resampling is introduced. Use sufficient negative
preamp to avoid clipping (the final integer output saturates). A filter must
be below the current sample rate's Nyquist frequency. Enabled DSP modifies
the samples; fully disabled DSP does not import NumPy/SciPy or process samples.
The first activation can take longer while loading the numeric libraries in a background worker.
Runtime toggle resets to configuration on restart. See [ADR-004](docs/adr-004.md). The Pi listening test
remains necessary to check performance and audible transitions.

## Two-source MVP — ADR-003

Run `sh mvp.sh` as before. The first run creates `.probe/radio.yaml` from
`radio.example.yaml`, so you can edit station names, URLs and order without
changing the code. Restart to reload the file. Qobuz is selected at startup.

| Console command | Action |
| --- | --- |
| `radio` | List radio presets |
| `radio lounge` | Switch to Pure Lounge (or use another preset ID) |
| `source` | Show selected source |
| `next` / `prev` | Next/previous track for Qobuz, preset for radio |
| `pause` / `play` | Pause/resume Qobuz or stop/reopen live radio |
| `qobuz` | Stop radio and re-enable Qobuz, then start playback |
| `quit` | Stop the MVP |

The presets are lounge, salad, radiotrance, lapfox, bfm and isekoi.
Radio always uses PyAV; the optional FLAC subprocess remains available for
Qobuz. The same explicit ALSA hw device is shared exclusively between sources.
While radio is playing, press Play in the Qobuz app to switch back automatically
if Loudness ALSA is still the active renderer on the same connection.
The source manager ignores older queued commands, playback messages arriving
during the initial handover, and Play snapshots on a reconnected renderer.
If the automatic switch is unavailable, type `qobuz` and press Play again. See [ADR-003](docs/adr-003.md).

## Integrated MVP — ADR-002

Run `sh mvp.sh` in an interactive terminal. It starts the fixed-volume ALSA
renderer and a separate Qobuz Connect controller in the same process, using
the existing `.probe/alsa.yaml` and login. Stop any other Loudness player
or controller first. As with `play.sh`, lower the amplifier volume before
playing, and optionally pass an explicit `hw:` device as the first argument.

Select **Loudness ALSA** in the Qobuz app. The controller appears separately
as **Loudness Controller**; do not select it as an audio output.

Type `queue`, `titles`, `refresh`, `play`, `pause`, `next` or `prev` in the
same terminal. Transport commands target the account’s active renderer via
Qobuz Connect. Check the selected output before sending them. The queue
is refreshed from Qobuz on edits. `reconnect` closes only the controller
socket; it should reconnect after about five seconds while playback continues.
Use `quit` or Ctrl+C to stop both components. With no interactive terminal,
the player and controller run without console commands.

The existing `play.sh` and `controller.sh` remain available independently.
See [ADR-002](docs/adr-002.md) for the decision and limitations.

## Standalone controller experiment

Keep `sh play.sh` running and select **Loudness ALSA** from the Qobuz app.
In a second terminal in this checkout, run `sh controller.sh --device-info`. This reads
the existing sign-in from `.probe/credentials.json` and requests a fresh
WebSocket token. It starts no speaker, audio backend or HTTP service.
It depends on the pinned proxy's protobufs and private framing helpers.

The first run is read-only. Check for "Joined Qobuz Connect", a queue
version and track IDs. Compare the marked item with the phone. Try
reordering, removing and shuffling on the phone. Check that the player
keeps playing and remains selected. The tested join uses a distinct
device identity and may add "Loudness Controller" to the picker. Omit
`--device-info` to experiment with a device-free join. Leave the original
output selected. Never paste login files or tokens into a bug report.

| Command | Probe behaviour |
| --- | --- |
| `queue` | Print the latest main queue in server play order. Autoplay extras are counted separately. |
| `titles` | Fetch artist and title for the first 30 rows, cached for this run. Repeat to retry missing titles. |
| `refresh` | Request queue and active renderer state again. |
| `quit` | Close only the controller. Restart manually after disconnect or expiry. |

For transport tests, lower the amplifier volume, verify the active output
on the phone, then restart with `sh controller.sh --device-info --control`. Commands
affect the account's **currently active renderer**, which can change during
the test. Try `pause`, `play`, `next` and `prev` one at a time. Wait for
each reported change before the next command. The probe never selects a
speaker, edits the queue or changes volume.

The field names in proxy 1.9.0 are provisional. This experiment interprets
session tag 2 as the active renderer ID and renderer state tag 5 as the
queue item ID. If the marker disagrees with the phone, stay in read-only
mode. Skips require a matching item and versioned snapshot, stop at the
queue boundary and do not implement repeat or autoplay. The live handshake
and these interpretations still need checking on the account.

## Qobuz to ALSA

This small player runs Qobuz Connect and audio output in one process.
`qobuz.py` registers a Qobuz source with unmodified Qobuz Proxy 1.9.0.
Under ADR-001, the source hands `audio/player.py` a `PlayableResource` containing
the URI, metadata and playback capabilities. Qobuz owns URL renewal and the
queue. PyAV opens the resource, and Loudness owns PCM output and timing.
Only `audio/pyav_decoder.py` uses PyAV types.
The silent probe remains available separately.

**Lower the amplifier volume before pressing Play.** Output is fixed at full
digital level. Loudness advertises device-controlled volume to Qobuz Connect.
The upstream player ignores remote volume requests and reports 100%.
Use the Audiolab for volume, even if the app still displays a slider.

### Fixed volume and upgrades

Set `audio_device` on the single speaker in `.probe/alsa.yaml`. The launcher
creates that file from `alsa.example.yaml` on first run. Keep the existing
speaker name, UUID, ports and quality. For example, the relevant fields are

```yaml
    backend: local
    audio_device: "hw:Interface,0"
    audio_fixed_volume: true
```

Use `aplay -l` to identify the hardware. Only direct `hw:` outputs are accepted.
Older configurations with `backend: stub` or `audio_device: loudness` still
default to `hw:Interface,0`. The application translates them in memory and
preserves the speaker identity. A device passed to `sh play.sh hw:USB,0`
overrides the configured output for that run only.

While the ALSA app runs, `loudness_factory` replaces the factory reference
in `qobuz_proxy.speaker`. Other devices delegate to the original factory.
The override is restored on exit. This depends on upstream 1.9.0 internals.
Review the version guard and run the protocol and PCM tests before upgrading.
The silent probe keeps its own separate registration.

### Run on Raspberry Pi OS

Use Git, uv, Python 3.10+ and libasound. uv installs PyAV. The `flac`
executable is only needed for the optional reference path and capture tests.
If the audio tools are missing, run `sudo apt install flac alsa-utils`.
Check the USB card name with `aplay -l`. Close the silent probe first.
If the production proxy is running, temporarily stop it to free the hardware.

```sh
cd ~/src/loudness
git pull --ff-only
sudo systemctl stop qobuz-proxy.service
sh play.sh
```

Check the output and decoder printed at startup. Select **Loudness ALSA** in Qobuz and play
a lossless track. The launcher shares the silent probe's credential cache
and ports, with separate settings in `.probe/alsa.yaml`. If necessary,
sign in via [the local web UI](http://streamer.local:18689/).
Look for the track title and native PCM format in the terminal. Compare
the displayed rate with the DAC when changing from CD to hi-res audio.

Press Ctrl+C to exit. If you stopped the production service, restore it with
`sudo systemctl start qobuz-proxy.service`.

### Signal path and limitations

- PyAV decodes off the event loop. Each ALSA write finishes before the player
  pulls the next PCM block. There is no unbounded queue. Network stalls can
  delay cancellation until a blocking read returns.
- FLAC uses packed integer samples at native rate with no DSP, gain or
  resampling. 16-bit samples use S16_LE. PyAV puts 24-bit samples in the high
  bits of S32_LE. A 32-bit container in the log is expected for 24-bit music.
  Other codecs may require sample format conversion, e.g. planar float to S32.
- The first successful write starts playback reporting. ALSA delay is deducted
  from the position estimate. Pause closes the device. Seek and resume trim
  decoded samples after a backwards seek. Where seeking fails, the decoder
  can restart and discard earlier frames. An initial 401/403 triggers one
  request for a fresh URL.
- Qobuz is the only live source in this MVP. Local files are exercised by tests.
  No playlist browser or spectrum yet. The integrated MVP adds radio and optional DSP.

### Gapless experiment (PyAV)

Play a continuous album and let it advance naturally. Look for `Gapless: armed`,
`Gapless: ready` and `Gapless: switching`. Qobuz Connect supplies the next item
when available. Loudness starts decoding it within the last six seconds
(immediately if duration is unknown), retaining roughly half a second of PCM.
A queue edit discards the old preview.

At decoder EOF, a ready preview with the same sample rate, channel count and
PCM format continues on the open ALSA handle. There is no fade or silence
insertion. Qobuz is notified at handoff, so the title can lead the audible
change by the buffered audio. A missing, late, failed or incompatible preview
uses normal track completion and may leave a gap. Manual skips still interrupt.
The test compares two separate FLAC streams against their original continuous
PCM on a virtual ALSA output. Listen on the DAC to check real-time behaviour.

For comparison, stop the player and run `LOUDNESS_DECODER=flac sh play.sh`
to use the previous FLAC-only subprocess with the same output device.
An ordinary `sh play.sh` selects PyAV again.

Run `uv run python -m unittest -v` to test both modes. With flac and libasound
installed, the audio test serves generated FLAC over loopback and compares
captured ALSA bytes to the original integers using a private file output.
It checks both decoders and PyAV seeks on disk and over HTTP with and without
byte ranges. It also exercises URL renewal and reopening without touching your DAC.
The reference decoder and PCM writer are adapted from
[djcult/qobuz-proxy](https://github.com/djcult/qobuz-proxy/tree/28547f6659e22298efc8e0c8150917a6f494c08e/qobuz_proxy/backends/alsa)
under the [MIT licence](audio/LICENSE).

## Silent probe

This silent probe tests whether an independent application can receive a resolved
Qobuz Connect stream URL using unmodified [Qobuz Proxy](https://github.com/leolobato/qobuz-proxy).
Loudness registers its backend under the existing `stub` name, creates
`QobuzProxy` itself and passes that instance to `ProbeAdapter`. Upstream still
runs authentication, discovery, Connect and shutdown. The adapter looks up the
current probe speaker on each command because login and configuration changes
can replace it. Session release and URL refresh use private upstream attributes.
The upstream dependency is pinned to commit `9d04c29` (1.9.0).

### Try the silent probe on the Pi

With Git, uv and Python 3.10+ available, run in an interactive terminal:

```sh
git clone https://github.com/djcult/loudness.git
cd loudness
sh run.sh
```

1. On your trusted LAN, open [the probe web UI](http://streamer.local:18689/) and sign in to Qobuz. Substitute the Pi's IP if needed.
2. Select **Loudness Probe** in the Qobuz app and press Play. The terminal should show the artist, title, track ID and full signed URL.
3. Type `status` twice a few seconds apart. Check the advancing clock. Pause, seek and resume in the app and watch the terminal.
4. Play an album and type `next`. Reorder or remove the next track in the app and check again. Look for `set_next_track` and `clear_next_track` with the current position in milliseconds.
5. Type `nearend` and let the clock run. With an armed track, look for `gapless` and check the app switches titles. Otherwise the upstream player handles ordinary completion.
6. Type `release` to simulate radio taking over. Check for an idle speaker, then reselect **Loudness Probe** in Qobuz and play another track.
7. Switch back to your normal speaker and press Ctrl+C when finished.

### Probe terminal commands

Enter one command per line. The commands require exactly one active probe speaker.

| Command | Effect |
|---|---|
| `status` | Show upstream and backend state, elapsed time, buffering, current metadata and quality IDs. |
| `next` | Inspect the prepared track and queue item ID without skipping. |
| `nearend` | Move the simulated clock to five seconds before the end, preserving pause and buffering. |
| `end` | Complete a playing track immediately, including any prepared transition. |
| `buffer` | Toggle low buffer status and freeze or unfreeze the clock. A paused track stays paused. |
| `error` | Inject a decoder failure, discard the prepared track and report an error upstream. Select another track to recover. |
| `refresh` | Ask for a fresh URL and display it without restarting playback. Compare the URL IDs to see whether it changed. |
| `release` | Release the Connect session and clear the silent transport. No radio audio starts. |

The clock uses monotonic time. A track with unknown duration needs `end` to finish.
The probe simulates gapless callbacks without downloading the next track. It cannot
measure physical continuity, DAC timing, URL validity or decoded sample accuracy.
A real engine must also cancel pending starts and reject revoked sessions.

The requested quality is the current upstream ceiling. The resolved quality
comes from cached Qobuz metadata. IDs are 5 (MP3), 6 (CD), 7 (up to 96 kHz)
and 27 (up to 192 kHz). Try changing quality in the app during a track and
compare these IDs with the sample rate and bit depth supplied at handoff.
A question mark means the corresponding information was unavailable.

**Live tests can affect listening history.** The probe never opens ALSA or
fetches audio, but upstream reports plays and can advance through an album.
Selecting the probe can move the active session away from your normal speaker.

Keep the signed URL private. The probe hides it when stdout is redirected.
Use a terminal without session logging. The upstream web UI listens on port
18689 and the speaker uses 18690. Keep these ports on your trusted LAN.
The launcher copies the example config once and keeps the writable config
and credential cache in the ignored `.probe/` directory. Use a clean shell
without production Qobuz environment overrides.

### Offline probe integration tests

```sh
uv run python -m unittest -v
```

After dependency installation this needs no account or DAC. It uses upstream
configuration, speaker configuration translation, backend factory, queue
and player with a simulated metadata service. It checks that the exact URL
reaches terminal output and stays out of redirected output.

The second test simulates selection, URL refresh, release, a delayed Play
and fresh selection using the upstream command handler. Discovery and WebSocket
network startup, metadata responses and listening reports are mocked.

The transport tests exercise a controllable clock and a real timer, including
pause, seek, buffering, stale timer cancellation, unknown durations, error
recovery, queue replacement, gapless callbacks and ordinary completion.
Run the suite before changing the upstream pin and repeat the Pi checks after
an upgrade. Only the live checks exercise cloud discovery and app behaviour.
