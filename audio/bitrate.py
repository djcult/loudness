"""Rolling encoded audio payload bitrate, measured in media time."""

from collections import deque
from math import isfinite


class PacketBitrate:
    """Keep approximately five seconds of whole packets; never count PCM bytes."""

    def __init__(self):
        self._window = deque()
        self._seconds = 0.0
        self._bytes = 0
        self._pending = 0

    def add(self, size: int, seconds: float):
        if size <= 0:
            return
        self._pending += size
        if seconds <= 0 or not isfinite(seconds):
            return
        self._window.append((seconds, self._pending))
        self._seconds += seconds
        self._bytes += self._pending
        self._pending = 0
        # Keep the packet overlapping the start of the five-second window.
        while self._window and self._seconds - self._window[0][0] >= 5:
            duration, size = self._window.popleft()
            self._seconds -= duration
            self._bytes -= size

    @property
    def bitrate(self):
        # Avoid a misleading instantaneous reading when a connection starts.
        if self._seconds >= 1:
            return round(self._bytes * 8 / self._seconds)
        return None
