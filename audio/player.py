"""Play one native FLAC stream. The caller supplies the URL and owns the queue."""

import asyncio
import logging

from .decoder import DecoderError, FlacProcessDecoder
from .pcm import PcmDevice, PcmFormat

log = logging.getLogger(__name__)


async def _call(function, *args):
    # Cancellation must not close the handle under a running native call.
    work = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await work
        raise


class FlacPlayer:
    def __init__(self, pcm: PcmDevice):
        self.pcm = pcm
        self.position_ms = 0

    async def play(self, url: str, offset_ms: int, on_started) -> None:
        self.position_ms = offset_ms
        rate = frames = 0
        complete = False

        async def configure(fmt: PcmFormat):
            nonlocal rate
            rate = fmt.sample_rate
            await _call(self.pcm.open, fmt)
            log.info("Native PCM: %d Hz, %d-bit, %d channels",
                     rate, fmt.bits_per_sample, fmt.channels)

        def write(data):
            count = self.pcm.write(data)
            return count, self.pcm.delay_frames() or 0

        async def consume(data):
            nonlocal frames
            count, delay = await _call(write, data)
            if not frames:
                on_started()
            frames += count
            self.position_ms = offset_ms + max(0, frames - delay) * 1000 // rate

        try:
            await FlacProcessDecoder().decode(
                url, skip_ms=offset_ms, on_format=configure, on_pcm=consume
            )
            if not frames:
                raise DecoderError("No samples at the requested position")
            await _call(self.pcm.drain)
            complete = True
            self.position_ms = offset_ms + frames * 1000 // rate
        finally:
            def close():
                try:
                    if not complete:
                        self.pcm.drop()
                finally:
                    self.pcm.close()

            await _call(close)
