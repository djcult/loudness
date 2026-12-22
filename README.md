# Loudness

## Qobuz to ALSA

This small player runs Qobuz Connect and audio output in one process.
`qobuz.py` registers a Qobuz source with unmodified Qobuz Proxy 1.9.0.
It passes the resolved URL to `audio/player.py`, which has no Qobuz dependency.
The silent probe remains available separately.

**Lower the amplifier volume before pressing Play.** Output is fixed at full
digital level. Loudness advertises device-controlled volume to Qobuz Connect.
The upstream player ignores remote volume requests and reports 100%.
Use the Audiolab for volume, even if the app still displays a slider.

### Fixed volume and upgrades

The ALSA launcher uses upstream's local speaker mode with
`audio_device: loudness` and `audio_fixed_volume: true`. The device name
here selects the Loudness backend. The argument to `play.sh` still selects
the physical ALSA device. Existing `.probe/alsa.yaml` files with `backend: stub`
are translated in memory at startup, preserving the speaker UUID and name.
No manual configuration edit is needed. Reselect the speaker after restarting.

While the ALSA app runs, `loudness_factory` replaces the factory reference
in `qobuz_proxy.speaker`. Other devices delegate to the original factory.
The override is restored on exit. This depends on upstream 1.9.0 internals.
Review the version guard and run the protocol and PCM tests before upgrading.
The silent probe keeps its own separate registration.

### Run on Raspberry Pi OS

Use Git, uv, Python 3.10+, the reference `flac` command and libasound.
If the audio tools are missing, run `sudo apt install flac alsa-utils`.
Check the USB card name with `aplay -l`. Close the silent probe first.
If the production proxy is running, temporarily stop it to free the hardware.

```sh
cd ~/src/loudness
git pull --ff-only
sudo systemctl stop qobuz-proxy.service
sh play.sh hw:Interface,0
```

The device argument defaults to `hw:Interface,0`. Substitute the card name
reported by ALSA if it differs. Select **Loudness ALSA** in Qobuz and play
a lossless track. The launcher shares the silent probe's credential cache
and ports, with separate settings in `.probe/alsa.yaml`. If necessary,
sign in via [the local web UI](http://streamer.local:18689/).
Look for the track title and native PCM format in the terminal. Compare
the displayed rate with the DAC when changing from CD to hi-res audio.

Press Ctrl+C to exit. If you stopped the production service, restore it with
`sudo systemctl start qobuz-proxy.service`.

### Signal path and limitations

- The reference decoder reads native FLAC from HTTP and emits signed integer
  PCM. ALSA must accept the stream's rate, channels and exact sample format.
  There is no software gain, DSP, mixing, dithering or resampling.
- 16-bit samples use S16_LE. 24-bit samples occupy the high 24 bits of S32_LE
  with eight zero low bits. There is no fallback to a mixer or a lower rate.
- The backend reports playback after the first write and waits for ALSA to
  drain before signalling completion. The position estimate subtracts ALSA's
  reported delay. Pause closes the device. Seek and resume decode from
  the start and discard earlier frames, so long seeks can take time.
  Startup times out after 30 seconds. HTTP 401/403 triggers one URL refresh.
- This version supports native FLAC only. No MP3, gapless audio, spectrum
  monitor or radio playback. Probe commands apply only to the silent mode.

Run `uv run python -m unittest -v` to test both modes. With flac and libasound
installed, the audio test serves generated FLAC over loopback and compares
captured ALSA bytes to the original integers using a private file output.
It tests URL renewal, cancellation and reopening without touching your DAC.
The decoder and PCM writer are adapted from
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
