"""Play one resource. The caller supplies its URI and owns the queue."""

import asyncio
import logging
from dataclasses import dataclass, field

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


@dataclass(frozen=True)
class PlayableResource:
    uri: str = field(repr=False)
    title: str = ""
    artist: str = ""
    duration_ms: int = 0
    seekable: bool = True
    is_live: bool = False


class AudioPlayer:
    def __init__(self, pcm: PcmDevice, decoder: str = "pyav"):
        self.decoder = decoder
        self.pcm = pcm
        self.position_ms = 0

    async def play(self, resource: PlayableResource, offset_ms: int, on_started) -> None:
        if offset_ms and not resource.seekable:
            raise DecoderError("Resource does not support seeking")
        self.position_ms = offset_ms
        rate = frames = 0
        complete = False

        async def configure(fmt: PcmFormat):
            nonlocal rate
            rate = fmt.sample_rate
            await _call(self.pcm.open, fmt)
            log.info("%s PCM: %d Hz, %d-bit container, %d channels",
                     self.decoder, rate, fmt.bits_per_sample, fmt.channels)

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
            if self.decoder == "flac":
                await FlacProcessDecoder().decode(
                    resource.uri, skip_ms=offset_ms, on_format=configure, on_pcm=consume
                )
            else:
                from .pyav_decoder import decode

                blocks = decode(resource.uri, offset_ms)
                output = None
                try:
                    # ALSA backpressure limits this MVP to one decoded block in flight.
                    while (block := await _call(next, blocks, None)) is not None:
                        fmt, data = block
                        if not data:
                            continue
                        if output is None:
                            await configure(fmt)
                            output = fmt
                        elif fmt != output:
                            raise DecoderError("PCM format changed during playback")
                        await consume(data)
                finally:
                    await _call(blocks.close)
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
