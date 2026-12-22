"""Display Qobuz Connect handoffs without opening the URL or an audio device."""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from qobuz_proxy import QobuzProxy, load_config
from qobuz_proxy.cli import setup_logging
from qobuz_proxy.backends import BackendRegistry, PlaybackState

from transport import Item, SilentTransport, url_info

COMMANDS = "status refresh release next nearend end buffer error".split()
HELP = "Commands: " + ", ".join(COMMANDS) + ". Ctrl+C exits."


def display_url(url: str) -> None:
    # Signed URLs grant access. Keep them out of redirected service logs.
    print(url if sys.stdout.isatty() else "[URL hidden outside a terminal]", flush=True)


class UrlProbe(SilentTransport):
    def _begin(self, item: Item) -> None:
        event = "gapless" if self.pending is item else "play"
        logging.getLogger("loudness").info("%s track=%s", event, item.metadata.track_id)
        super()._begin(item)
        print(f"\n[LOUDNESS] {event} {item.describe()}")
        display_url(item.url)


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
        if cmd not in COMMANDS:
            print(HELP)
            return
        speaker = self._speaker()
        if speaker is None:
            print("Expected one active probe speaker. Check sign-in and configuration.")
            return
        backend = speaker._backend
        item = backend.current
        if cmd == "status":
            print(f"{speaker.name}: {speaker.get_status()['status']}")
            print(f"Backend: {(await backend.get_state()).name} at {backend.position_ms}ms "
                  f"buffering={backend.buffering}")
            if item:
                print(item.describe())
                service = speaker._metadata_service
                quality, _, _ = service.get_track_format(item.metadata.track_id)
                print(f"Requested max quality={service.max_quality} resolved={quality or '?'}")
        elif cmd == "next":
            pending = backend.pending
            print(f"Queue {pending.queue_id}: {pending.describe()}" if pending else "Nothing armed.")
        elif cmd == "release":
            await speaker._on_external_playback()
            await speaker._backend.stop()
            print("Released Qobuz. Select the probe again to resume testing.")
        elif not item:
            print("Play a track first.")
        elif cmd == "error":
            backend.inject_error()
        elif cmd == "buffer":
            backend.toggle_buffer()
        elif cmd == "nearend":
            if item.metadata.duration_ms > 0:
                await backend.seek(max(0, item.metadata.duration_ms - 5000))
            else:
                print("Unknown duration. Use end instead.")
        elif cmd == "end":
            if backend.buffering or await backend.get_state() != PlaybackState.PLAYING:
                print("Resume playback and clear buffering first.")
            else:
                backend.finish()
        else:
            player = speaker._player
            track = player.current_track
            if not track or player.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED):
                print("Play a track before requesting a fresh URL.")
                return
            url = await speaker._metadata_service.refresh_streaming_url(track.track_id)
            if (speaker is not self._speaker() or backend.current is not item
                    or player.current_track is not track
                    or player.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)):
                print("Playback changed. Ignored the refresh result.")
            elif url:
                print(f"[LOUDNESS] URL refresh for track {track.track_id} {url_info(url)}")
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
        print(HELP)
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
