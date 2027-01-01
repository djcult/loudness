"""Play resources through one ALSA handle while the output format matches."""

import asyncio
import logging
from dataclasses import dataclass, field

from .decoder import DEFAULT_READ_TIMEOUT_SECONDS, DecoderError, FlacProcessDecoder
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
    artwork_url: str = field(default="", repr=False)
    buffer_seconds: float = 0
    read_timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS


class AudioPlayer:
    def __init__(self, pcm: PcmDevice, decoder: str = "pyav"):
        self.decoder = decoder
        self.pcm = pcm
        self.position_ms = 0
        self.audio_format: PcmFormat | None = None
        self._next = None
        self._warming = None
        self._prepared = None
        self._cleanup = set()

    def queue_next(self, resource, transition):
        self.clear_next()
        self._next = (resource, transition)

    def clear_next(self):
        self._next = None
        self._discard_preview()

    def _discard_preview(self):
        # A pending open can still be blocked in FFmpeg. Its task owns the
        # decoder until it returns and must never delay the current output.
        if self._warming is not None:
            self._warming.cancel()
            self._warming = None
        if self._prepared is not None:
            blocks, _, _ = self._prepared
            self._prepared = None
            task = asyncio.create_task(_call(blocks.close))
            self._cleanup.add(task)
            task.add_done_callback(self._cleanup.discard)

    async def _prepare(self, resource, output):
        from .pyav_decoder import decode

        blocks = decode(resource.uri, 0)
        try:
            # Keep the decoded prefix bounded. Continue from this same iterator.
            prefix = []
            size = 0
            while size < output.sample_rate * output.channels * (output.bits_per_sample // 8) // 2:
                block = await _call(next, blocks, None)
                if block is None:
                    break
                fmt, data = block
                if fmt != output:
                    log.debug("Gapless: format change, using normal advance")
                    return
                if not data:
                    continue
                prefix.append(data)
                size += len(data)
            if prefix and self._warming is asyncio.current_task():
                self._prepared = (blocks, prefix, fmt)
                blocks = None
                log.debug("Gapless: ready (%d bytes)", size)
        except Exception as exc:
            log.warning("Gapless: prefetch failed (%s), using normal advance", type(exc).__name__)
        finally:
            if blocks is not None:
                await _call(blocks.close)

    def _log_format(self, fmt):
        codec = fmt.source_codec or ("flac" if self.decoder == "flac" else "unknown")
        bits = fmt.source_bits or (fmt.bits_per_sample if self.decoder == "flac" else None)
        details = [f"{codec.upper()} {fmt.sample_rate / 1000:g} kHz"]
        if bits:
            details.append(f"{bits}-bit")
        if fmt.source_bitrate and fmt.source_bitrate > 0:
            details.append(f"{fmt.source_bitrate / 1000:g} kbps")
        details.append({1: "mono", 2: "stereo"}.get(fmt.channels, f"{fmt.channels} channels"))
        log.info("%s PCM: source=%s, container=%d-bit",
                 self.decoder, "/".join(details), fmt.bits_per_sample)

    async def play(self, resource: PlayableResource, offset_ms: int, on_started) -> None:
        if offset_ms and not resource.seekable:
            raise DecoderError("Resource does not support seeking")
        self.position_ms = offset_ms
        self.audio_format = None
        rate = frames = skipped_blocks = 0
        complete = False
        started = False
        output = None

        async def configure(fmt: PcmFormat):
            nonlocal rate
            rate = fmt.sample_rate
            await _call(self.pcm.open, fmt)
            self.audio_format = fmt
            self._log_format(fmt)

        def write(data):
            count = self.pcm.write(data)
            return count, self.pcm.delay_frames() or 0

        async def consume(data):
            nonlocal frames, started
            count, delay = await _call(write, data)
            if not started:
                started = True
                on_started()
            frames += count
            self.position_ms = offset_ms + max(0, frames - delay) * 1000 // rate

            # Avoid opening a signed stream minutes before it is needed.
            if (self.decoder == "pyav" and not resource.buffer_seconds
                    and self._next and not self._next[0].buffer_seconds and self._warming is None
                    and (resource.duration_ms or 0) - self.position_ms <= 6000):
                self._warming = asyncio.create_task(
                    self._prepare(self._next[0], output)
                )

        try:
            if self.decoder == "flac":
                await FlacProcessDecoder().decode(
                    resource.uri, skip_ms=offset_ms, on_format=configure, on_pcm=consume
                )
            elif resource.buffer_seconds > 0:
                from .buffer import buffered_blocks
                from .pyav_decoder import decode

                blocks = (decode(resource.uri, offset_ms, measure_bitrate=True,
                                 read_timeout_seconds=resource.read_timeout_seconds)
                          if resource.is_live else decode(resource.uri, offset_ms))
                try:
                    async with buffered_blocks(blocks, resource.buffer_seconds, _call) as buffered:
                        async for fmt, data in buffered:
                            if output is None:
                                await configure(fmt)
                                output = fmt
                            await consume(data)
                            if resource.is_live:
                                self.audio_format = fmt
                finally:
                    self._discard_preview()
                    await _call(blocks.close)
            else:
                from .pyav_decoder import decode

                blocks = (decode(resource.uri, offset_ms, measure_bitrate=True,
                                 read_timeout_seconds=resource.read_timeout_seconds)
                          if resource.is_live else decode(resource.uri, offset_ms))
                try:
                    while True:
                        # Decode only when ALSA has accepted the preceding block.
                        while (block := await _call(next, blocks, None)) is not None:
                            fmt, data = block
                            if not data:
                                skipped_blocks += 1
                                continue
                            if output is None:
                                await configure(fmt)
                                output = fmt
                            elif fmt != output:
                                raise DecoderError("PCM format changed during playback")
                            await consume(data)
                            if resource.is_live:
                                self.audio_format = fmt
                        # Only commit at real decoder EOF. Never pad, crossfade,
                        # or wait here for an incomplete network request.
                        if not self._prepared:
                            if self._next:
                                log.debug("Gapless: no compatible preview at EOF")
                            break
                        blocks, prefix, next_format = self._prepared
                        resource, transition = self._next
                        self._prepared = self._warming = self._next = None
                        offset_ms = frames = skipped_blocks = self.position_ms = 0
                        transition()
                        self.audio_format = next_format
                        self._log_format(next_format)
                        for data in prefix:
                            await consume(data)
                finally:
                    self._discard_preview()
                    await _call(blocks.close)
            if not frames:
                raise DecoderError(
                    f"No samples at the requested position "
                    f"(offset={offset_ms}ms, reported duration={resource.duration_ms}ms, "
                    f"discarded decoder blocks={skipped_blocks})"
                )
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
