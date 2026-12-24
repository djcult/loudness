"""Test the optional PCM FIFO without network or audio hardware."""

import asyncio
import threading
import unittest
from unittest.mock import Mock, patch

from audio.decoder import DecoderError
from audio.pcm import PcmFormat
from audio.player import AudioPlayer, PlayableResource

FORMAT = PcmFormat(10, 1, 16)
BLOCKS = [bytes([i, 0, i, 0]) for i in range(1, 9)]


class Output:
    def __init__(self):
        self.open = Mock()
        self.drain = Mock()
        self.drop = Mock()
        self.close = Mock()
        self.written = []

    def write(self, data):
        self.written.append(data)
        return len(data) // 2

    def delay_frames(self):
        return 0


async def wait_for(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.001)
    await asyncio.wait_for(poll(), 3)


class BufferTest(unittest.IsolatedAsyncioTestCase):
    async def test_direct_path_has_no_prefetch(self):
        pcm = Output()

        def decode(*_):
            for i, data in enumerate(BLOCKS):
                self.assertEqual(len(pcm.written), i)
                yield FORMAT, data

        with patch("audio.pyav_decoder.decode", decode), patch(
            "audio.buffer.buffered_blocks", side_effect=AssertionError("Unexpected buffer")
        ):
            await AudioPlayer(pcm).play(PlayableResource("unused"), 0, Mock())
        self.assertEqual(pcm.written, BLOCKS)

    async def test_prefill_bounded_and_concurrent_without_changing_pcm(self):
        pcm = Output()
        decoded = []
        writing = threading.Event()
        release = threading.Event()
        started = Mock()
        player = AudioPlayer(pcm)
        original_write = pcm.write

        def decode(*_):
            for data in BLOCKS:
                decoded.append(data)
                yield FORMAT, data

        def write(data):
            if not pcm.written:
                # Five source frames requested, three two-frame blocks ready.
                self.assertGreaterEqual(len(decoded), 3)
                writing.set()
                if not release.wait(4):
                    raise TimeoutError("Test write gate timed out")
            return original_write(data)

        pcm.write = write
        with patch("audio.pyav_decoder.decode", decode):
            task = asyncio.create_task(player.play(
                PlayableResource("unused", buffer_seconds=0.5), 0, started
            ))
            try:
                await wait_for(writing.is_set)
                # Producer can decode while ALSA is blocked, but never run
                # ahead by more than the duration plus one complete block.
                await wait_for(lambda: len(decoded) >= 4)
                await asyncio.sleep(0.05)
                self.assertEqual(len(decoded), 4)
                started.assert_not_called()
            finally:
                release.set()
                await asyncio.wait_for(task, 4)
        self.assertEqual(pcm.written, BLOCKS)
        self.assertEqual(player.position_ms, 1600)
        started.assert_called_once()
        pcm.open.assert_called_once_with(FORMAT)
        pcm.drain.assert_called_once()
        pcm.drop.assert_not_called()

    async def test_short_stream_and_decoder_error(self):
        for fail in (False, True):
            pcm = Output()
            closed = Mock()

            def decode(*_):
                try:
                    yield FORMAT, BLOCKS[0]
                    if fail:
                        raise DecoderError("decoder failed")
                finally:
                    closed()

            with patch("audio.pyav_decoder.decode", decode):
                coroutine = AudioPlayer(pcm).play(
                    PlayableResource("unused", buffer_seconds=10), 0, Mock()
                )
                if fail:
                    with self.assertRaisesRegex(DecoderError, "decoder failed"):
                        await asyncio.wait_for(coroutine, 3)
                    pcm.drop.assert_called_once()
                else:
                    await asyncio.wait_for(coroutine, 3)
                    pcm.drain.assert_called_once()
                self.assertEqual(pcm.written, BLOCKS[:1])
                closed.assert_called_once()
                pcm.close.assert_called_once()

    async def test_starvation_logs_and_recovers_without_inserting_samples(self):
        pcm = Output()
        release = threading.Event()

        def decode(*_):
            yield FORMAT, BLOCKS[0]
            if not release.wait(4):
                raise TimeoutError("Test decoder gate timed out")
            yield FORMAT, BLOCKS[1]

        with patch("audio.pyav_decoder.decode", decode), self.assertLogs(
            "audio.buffer", "WARNING"
        ) as logs:
            task = asyncio.create_task(AudioPlayer(pcm).play(
                PlayableResource("unused", buffer_seconds=0.2), 0, Mock()
            ))
            try:
                await wait_for(lambda: any("starved" in msg for msg in logs.output))
            finally:
                release.set()
                await asyncio.wait_for(task, 4)
        self.assertEqual(pcm.written, BLOCKS[:2])

    async def test_cancel_joins_decoder_before_close(self):
        pcm = Output()
        reading = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        started = Mock()

        def decode(*_):
            try:
                reading.set()
                if not release.wait(4):
                    raise TimeoutError("Test decoder gate timed out")
                yield FORMAT, BLOCKS[0]
            finally:
                closed.set()

        with patch("audio.pyav_decoder.decode", decode):
            task = asyncio.create_task(AudioPlayer(pcm).play(
                PlayableResource("unused", buffer_seconds=10), 0, started
            ))
            try:
                await wait_for(reading.is_set)
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(task.done())
                self.assertFalse(closed.is_set())
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 4)
        self.assertTrue(closed.is_set())
        pcm.open.assert_not_called()
        started.assert_not_called()
        pcm.drop.assert_called_once()
        pcm.close.assert_called_once()
