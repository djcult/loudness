"""Silent Qobuz backend with a monotonic playback clock and one queued item."""

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from qobuz_proxy.backends import AudioBackend, BackendTrackMetadata, BufferStatus, PlaybackState

log = logging.getLogger("loudness")


def url_info(url: str) -> str:
    """Compare signed URLs without logging their paths or query parameters."""
    digest = hashlib.sha256(url.encode()).hexdigest()[:10]
    return f"host={urlsplit(url).hostname} url_id={digest}"


@dataclass
class Item:
    metadata: BackendTrackMetadata
    url: str = field(repr=False)
    queue_id: int = 0

    def describe(self) -> str:
        m = self.metadata
        return (
            f"{m.artist} — {m.title} (track {m.track_id}) "
            f"duration={m.duration_ms or '?'}ms "
            f"rate={m.sample_rate or '?'}Hz depth={m.bit_depth or '?'}bit "
            f"{url_info(self.url)}"
        )


class SilentTransport(AudioBackend):
    def __init__(self, name="Loudness Probe", *, clock=time.monotonic):
        super().__init__(name)
        self.current: Item | None = None
        self.pending: Item | None = None
        self.buffering = False
        self._clock = clock
        self._base_ms = 0
        self._started = None
        self._timer: asyncio.TimerHandle | None = None

    @property
    def supports_gapless(self) -> bool:
        return True

    @property
    def position_ms(self) -> int:
        value = self._base_ms
        if self._started is not None:
            value += int((self._clock() - self._started) * 1000)
        duration = self.current.metadata.duration_ms if self.current else 0
        return min(value, duration) if duration > 0 else value

    def _freeze(self) -> None:
        self._base_ms = self.position_ms
        self._started = None
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def _start_clock(self) -> None:
        if self.current and self._state == PlaybackState.PLAYING and not self.buffering:
            self._started = self._clock()
            duration = self.current.metadata.duration_ms
            if duration > 0:
                remaining = max(0, duration - self._base_ms)
                self._timer = asyncio.get_running_loop().call_later(remaining / 1000, self.finish)

    async def connect(self) -> bool:
        log.info("connect")
        self._is_connected = True
        return True

    async def disconnect(self) -> None:
        log.info("disconnect")
        await self.stop()
        self._is_connected = False

    def _begin(self, item: Item) -> None:
        self._freeze()
        self.current, self.pending = item, None
        self.buffering = False
        self._base_ms = 0
        self._notify_state_change(PlaybackState.PLAYING)
        self._start_clock()

    async def play(self, url: str, metadata: BackendTrackMetadata) -> None:
        self._begin(Item(metadata, url))

    async def pause(self) -> None:
        self._freeze()
        log.info("pause at %dms", self.position_ms)
        if self.current:
            self._notify_state_change(PlaybackState.PAUSED)

    async def resume(self) -> bool:
        log.info("resume at %dms", self.position_ms)
        if not self.current:
            return False
        self._freeze()
        self._notify_state_change(PlaybackState.PLAYING)
        self._start_clock()
        return True

    def _reset(self, state: PlaybackState) -> None:
        self._freeze()
        self.current = self.pending = None
        self.buffering = False
        self._base_ms = 0
        self._notify_state_change(state)

    async def stop(self, *, next_track_id: str | None = None) -> None:
        log.info("stop at %dms next_track_id=%s", self.position_ms, next_track_id)
        self._reset(PlaybackState.STOPPED)

    async def seek(self, position_ms: int) -> None:
        if not self.current:
            return
        self._freeze()
        self._base_ms = max(0, position_ms)
        self._base_ms = self.position_ms  # clamp to known duration
        log.info("seek to %dms", self.position_ms)
        self._notify_position_update(self.position_ms)
        self._start_clock()

    async def set_next_track(self, url, metadata, queue_item_id=0) -> bool:
        if not self.current:
            return False
        self.pending = Item(metadata, url, queue_item_id)
        log.info("set_next_track at %dms queue=%s %s", self.position_ms,
                 queue_item_id, self.pending.describe())
        return True

    async def clear_next_track(self) -> None:
        log.info("clear_next_track at %dms", self.position_ms)
        self.pending = None

    def finish(self) -> None:
        if not self.current or self._state != PlaybackState.PLAYING or self.buffering:
            return
        log.info("end track=%s at %dms", self.current.metadata.track_id, self.position_ms)
        if self.pending:
            self._begin(self.pending)
            self._notify_next_track_started()
        else:
            self._reset(PlaybackState.STOPPED)
            self._notify_track_ended()

    def inject_error(self) -> None:
        log.info("error at %dms", self.position_ms)
        self._reset(PlaybackState.ERROR)
        self._notify_playback_error("Simulated decoder failure")

    def toggle_buffer(self) -> None:
        self._freeze()
        self.buffering = not self.buffering
        log.info("buffering=%s at %dms", self.buffering, self.position_ms)
        self._notify_buffer_status(BufferStatus.LOW if self.buffering else BufferStatus.OK)
        self._start_clock()

    async def get_buffer_status(self) -> BufferStatus:
        return BufferStatus.LOW if self.buffering else BufferStatus.OK

    async def get_position(self) -> int:
        return self.position_ms

    async def get_state(self) -> PlaybackState:
        return self._state

    async def set_volume(self, level: int) -> None:
        log.info("set_volume %d", level)
        self._volume = level

    async def get_volume(self) -> int:
        return self._volume
