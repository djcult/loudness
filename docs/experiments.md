# Standalone experiments

These launchers predate the integrated MVP and remain useful for isolating
protocol and decoder behaviour. Use the [README](../README.md) for the normal
player. Stop any competing player or controller before running an experiment.

## Standalone controller experiment

Keep `sh play.sh` running and select **LOUDNESS** from the Qobuz app.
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
queue boundary and do not implement repeat or autoplay. The live handshake, queue and transport were tested on the Pi with
`--device-info`. The protocol is still undocumented, and changes need
retesting against the account.

## Shared renderer identity experiment

Stop the integrated MVP and any production player/controller first. Run the
isolated renderer in one terminal:

```sh
sh play.sh --quiet-qobuz
```

Select the configured renderer (default `LOUDNESS`) and start music. Keep it
playing, then in a second terminal run:

```sh
sh controller.sh --renderer-identity
```

The controller uses the local `.probe/alsa.yaml` renderer identity (including
UUID, name, type and static audio capabilities). It requests its own token
and opens its own independent socket, but submits the same device UUID in
both framing and controller device info. Its quality capabilities are based
on the configured ceiling, which may differ from a dynamically negotiated
renderer value. The experiment does not change the renderer configuration,
use its token, or send renderer commands, and is read-only by default.

Check that the controller joins, `queue` and `titles` work, app reorders
propagate, the original renderer still plays and remains selected, and no
second entry appears. If playback stops, the renderer disconnects or the
selection changes, quit the experiment and reselect the renderer. A server
may treat identical device IDs as conflicting connections.

Only if read-only operation is stable, restart the experimental controller
with `--control` added and try pause/play/next/prev. Do not run the normal
controller simultaneously. The separate-UUID default is unchanged. This
experiment is wire-tested only; a successful join alone does not prove
dual-role support or correct registration lifecycle.

## Single-WebSocket dual-role experiment

The two-socket shared-identity experiment could join and see the queue, but
phone transport stopped working on the renderer. Test both roles on one
connection instead. Stop the integrated MVP and other renderer/controller
instances first. Run one of:

```sh
sh play.sh --quiet-qobuz --dual-role batch
sh play.sh --quiet-qobuz --dual-role after
```

- `batch`: append the controller join to the initial upstream renderer join
  batch. Use the exact same advertised device info.
- `after`: wait until the renderer receives activation, then send the same
  controller join on its existing socket.

Both modes preserve upstream authentication, subscription, codec message
sequence, send lock, and receive/renderer dispatch. No second WebSocket,
controller token, or account subscription is opened. The controller join
omits the explicit session UUID (as in the working two-socket shared-ID join);
the renderer already subscribed to its session channel. Controller session
confirmation must match the renderer session UUID. Upstream queue handlers
continue to receive their normal messages; the separate mirror observes
controller responses.

Select the configured renderer in the app and try playback, pause, resume,
next and previous in the app. In the console type `state` to inspect
join status, renderer activation and inbound message-type counts, then
`queue` and `titles`. Check whether the app lists only one device, whether the
audio continues and whether the queue reflects phone edits. Type `quit`
to stop both roles together. Re-run the other mode for comparison.

If the read-only test is stable, repeat with `--dual-role-control` to enable
local transport requests. The experiment is not in the integrated MVP.
A rejected controller join does not disable upstream renderer dispatch,
but the service may still disconnect or change renderer ownership. Stop
and restart normal playback if this happens. These tests validate wire
construction and local demultiplexing, not Qobuz's live support for dual roles.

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
