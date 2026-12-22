# Loudness

This silent probe tests whether an independent application can receive a resolved
Qobuz Connect stream URL using unmodified [Qobuz Proxy](https://github.com/leolobato/qobuz-proxy).
Loudness registers its backend under the existing `stub` name, creates
`QobuzProxy` itself and passes that instance to `ProbeAdapter`. Upstream still
runs authentication, discovery, Connect and shutdown. The adapter looks up the
current probe speaker on each command because login and configuration changes
can replace it. Session release and URL refresh use private upstream attributes.
The upstream dependency is pinned to commit `9d04c29` (1.9.0).

## Try it on the Pi

With Git, uv and Python 3.10+ available, run in an interactive terminal:

```sh
git clone https://github.com/djcult/loudness.git
cd loudness
sh run.sh
```

1. On your trusted LAN, open [the probe web UI](http://streamer.local:18689/) and sign in to Qobuz. Substitute the Pi's IP if needed.
2. Select **Loudness Probe** in the Qobuz app and press Play. The terminal should show the artist, title, track ID and full signed URL.
3. In the same terminal type `status` and press Enter. Expect `Loudness Probe: playing`.
4. Type `refresh` to request another signed URL for the current track. Qobuz may return the same URL. This only displays the result.
5. Type `release` to simulate switching to radio. The probe should become idle and stay running. Check with `status`. No radio audio is started.
6. Reselect **Loudness Probe** in Qobuz and play a different track. Check for a new URL, then switch back to your normal speaker and press Ctrl+C.

The commands require an interactive terminal and exactly one probe speaker.
This experiment tests session release. A real audio engine must also cancel
pending starts and reject commands for a revoked session.

The probe never fetches audio or opens ALSA. It simulates transport state so the
app may show playback and Qobuz may record a play. Position does not advance in
the backend and tracks do not automatically finish. Selecting the probe can
move the active Connect session away from your normal speaker.

Keep the signed URL private. The probe hides it when stdout is redirected.
Use a terminal without session logging. The upstream web UI listens on port
18689 and the speaker uses 18690. Keep these ports on your trusted LAN.
The launcher copies the example config once and keeps the writable config
and credential cache in the ignored `.probe/` directory. Use a clean shell
without production Qobuz environment overrides.

## Offline integration tests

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
