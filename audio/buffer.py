"""Optional bounded FIFO of decoded PCM; the direct player never uses it."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import logging
from math import ceil

from .decoder import DecoderError

log = logging.getLogger(__name__)


@asynccontextmanager
async def buffered_blocks(blocks, seconds, call):
    """Prefill a PCM FIFO, then decode concurrently with playback.

    The capacity is in source frames, not packets or decoder blocks. At most
    one decoder block can overshoot it. The producer is always joined before
    the caller closes the decoder, including on cancellation.
    """
    queue = deque()
    condition = asyncio.Condition()
    output = None
    frame_bytes = target_frames = queued_frames = 0
    finished = False
    error = None

    async def produce():
        nonlocal output, frame_bytes, target_frames, queued_frames, finished, error
        try:
            while True:
                async with condition:
                    await condition.wait_for(
                        lambda: not target_frames or queued_frames < target_frames
                    )
                block = await call(next, blocks, None)
                if block is None:
                    break
                fmt, data = block
                if not data:
                    continue
                if output is None:
                    output = fmt
                    frame_bytes = fmt.channels * (fmt.bits_per_sample // 8)
                    target_frames = ceil(seconds * fmt.sample_rate)
                elif fmt != output:
                    raise DecoderError("PCM format changed during playback")
                if not frame_bytes or len(data) % frame_bytes:
                    raise DecoderError("Decoded PCM is not frame-aligned")
                async with condition:
                    queue.append(block)
                    queued_frames += len(data) // frame_bytes
                    condition.notify_all()
        except Exception as exc:
            error = exc
        finally:
            async with condition:
                finished = True
                condition.notify_all()

    async def read():
        nonlocal queued_frames
        log.info("PCM buffer: prefilling %.1f seconds", seconds)
        async with condition:
            await condition.wait_for(
                lambda: finished or (target_frames and queued_frames >= target_frames)
            )
            if output is not None:
                log.info("PCM buffer: ready (%.2f seconds)", queued_frames / output.sample_rate)

        while True:
            async with condition:
                if not queue and not finished:
                    log.warning("PCM buffer starved: waiting for decoder")
                await condition.wait_for(lambda: queue or finished)
                if not queue:
                    if error is not None:
                        raise error
                    return
                block = queue.popleft()
                queued_frames -= len(block[1]) // frame_bytes
                condition.notify_all()
            yield block

    producer = asyncio.create_task(produce())
    try:
        yield read()
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
