"""Display Qobuz Connect handoffs without opening the URL or an audio device."""

import argparse
import asyncio
import sys
from pathlib import Path

from qobuz_proxy import QobuzProxy, load_config
from qobuz_proxy.cli import setup_logging
from qobuz_proxy.backends import AudioBackend, BackendRegistry, BackendTrackMetadata, PlaybackState


def display_url(url: str) -> None:
    # Signed URLs grant access. Keep them out of redirected service logs.
    print(url if sys.stdout.isatty() else "[URL hidden outside a terminal]", flush=True)


class UrlProbe(AudioBackend):
    """Silent transport. Position changes only on play, seek and stop."""

    def __init__(self, name: str = "Loudness Probe"):
        super().__init__(name)
        self.position_ms = 0

    async def connect(self) -> bool:
        self._is_connected = True
        return True

    async def disconnect(self) -> None:
        await self.stop()
        self._is_connected = False

    async def play(self, url: str, metadata: BackendTrackMetadata) -> None:
        self.position_ms = 0
        print(f"\n[LOUDNESS] {metadata.artist} — {metadata.title} (track {metadata.track_id})")
        display_url(url)
        self._notify_state_change(PlaybackState.PLAYING)

    async def pause(self) -> None:
        self._notify_state_change(PlaybackState.PAUSED)

    async def resume(self) -> bool:
        self._notify_state_change(PlaybackState.PLAYING)
        return True

    async def stop(self, *, next_track_id: str | None = None) -> None:
        self.position_ms = 0
        self._notify_state_change(PlaybackState.STOPPED)

    async def seek(self, position_ms: int) -> None:
        self.position_ms = position_ms

    async def get_position(self) -> int:
        return self.position_ms

    async def get_state(self) -> PlaybackState:
        return self._state

    async def set_volume(self, level: int) -> None:
        self._volume = level

    async def get_volume(self) -> int:
        return self._volume


def register() -> None:
    # Upstream 1.9.0 accepts "stub" and routes it through its generic factory.
    BackendRegistry.register("stub", UrlProbe)


class ProbeAdapter:
    """Keep private upstream access here. Speakers can change after login or edits."""

    def __init__(self, app: QobuzProxy):
        self.app = app

    def _speaker(self):
        matches = [s for s in self.app._speakers if isinstance(s._backend, UrlProbe)]
        return matches[0] if len(matches) == 1 else None

    async def command(self, line: str) -> None:
        cmd = line.strip().lower()
        if cmd not in ("status", "refresh", "release"):
            print("Commands: status, refresh, release. Ctrl+C exits.")
            return
        speaker = self._speaker()
        if speaker is None:
            print("Expected one active probe speaker. Check sign-in and configuration.")
            return
        if cmd == "status":
            print(f"{speaker.name}: {speaker.get_status()['status']}")
        elif cmd == "release":
            await speaker._on_external_playback()
            await speaker._backend.stop()
            print("Released Qobuz. Select the probe again to resume testing.")
        else:
            player = speaker._player
            track = player.current_track
            if not track or player.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED):
                print("Play a track before requesting a fresh URL.")
                return
            url = await speaker._metadata_service.refresh_streaming_url(track.track_id)
            if (speaker is not self._speaker() or player.current_track is not track
                    or player.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)):
                print("Playback changed. Ignored the refresh result.")
            elif url:
                print(f"[LOUDNESS] URL refresh for track {track.track_id}")
                display_url(url)
            else:
                print("No URL returned.")


async def console(adapter: ProbeAdapter) -> None:
    # A terminal reader can be cancelled on shutdown without blocking on input().
    loop = asyncio.get_running_loop()
    lines = asyncio.StreamReader()
    transport, _ = await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(lines), sys.stdin
    )
    try:
        print("Commands: status, refresh, release. Ctrl+C exits.")
        while line := await lines.readline():
            try:
                await asyncio.wait_for(adapter.command(line.decode(errors="replace")), timeout=15)
            except Exception as exc:
                print(f"Command failed ({type(exc).__name__}).")
    finally:
        transport.close()


async def run(config_path: Path) -> None:
    register()
    config = load_config(config_path)
    setup_logging(config.logging.level)
    app = QobuzProxy(config)
    adapter = ProbeAdapter(app)
    terminal = asyncio.create_task(console(adapter)) if sys.stdin.isatty() else None
    try:
        await app.run()
    finally:
        if terminal:
            terminal.cancel()
            await asyncio.gather(terminal, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    asyncio.run(run(parser.parse_args().config))
