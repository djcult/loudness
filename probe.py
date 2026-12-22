"""Display Qobuz Connect handoffs without opening the URL or an audio device."""

import sys

from qobuz_proxy.backends import AudioBackend, BackendRegistry, BackendTrackMetadata, PlaybackState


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
        # Signed URLs grant access. Keep them out of redirected service logs.
        print(url if sys.stdout.isatty() else "[URL hidden outside a terminal]", flush=True)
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


if __name__ == "__main__":
    from qobuz_proxy.cli import main

    register()
    raise SystemExit(main())
