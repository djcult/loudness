"""Audio checks use a private ALSA configuration and never open a physical DAC."""

import asyncio
import ctypes.util
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from qobuz_proxy import QobuzProxy, load_config
from qobuz_proxy.backends import BackendTrackMetadata, PlaybackState
from qobuz_proxy.speaker import Speaker

from audio.decoder import DecoderError
from audio.dsp import DspOutput, load_dsp
from audio.pcm import AlsaPcm, PcmFormat
from audio.player import AudioPlayer, PlayableResource
from qobuz import QobuzSource, loudness_factory


class PlaybackTest(unittest.IsolatedAsyncioTestCase):
    def test_reject_mixer(self):
        for device in ("default", "plughw:Interface,0"):
            with self.assertRaises(ValueError):
                AlsaPcm(device)

    async def test_nonseekable_resource(self):
        device = Mock()
        resource = PlayableResource("https://example.invalid/live", seekable=False, is_live=True)
        with self.assertRaisesRegex(DecoderError, "seeking"):
            await AudioPlayer(device).play(resource, 1000, Mock())
        device.open.assert_not_called()

    async def test_transport(self):
        positions = []

        async def play(resource, position, started):
            self.assertIsInstance(resource, PlayableResource)
            self.assertEqual(resource.uri, "url")
            self.assertEqual(resource.title, "Track")
            self.assertNotIn("url", repr(resource))
            positions.append(position)
            started()
            await asyncio.Event().wait()

        player = Mock(play=play, position_ms=0)
        backend = QobuzSource("test", player, None)
        ended = Mock()
        backend.on_track_ended(ended)
        await backend.play("url", BackendTrackMetadata("1", title="Track"))
        player.position_ms = 1200
        await backend.pause()
        self.assertTrue(await backend.resume())
        await backend.pause()
        await backend.seek(3500)
        self.assertEqual(await backend.get_state(), PlaybackState.PAUSED)
        self.assertTrue(await backend.resume())
        await backend.seek(5000)
        await backend.set_volume(2)
        self.assertEqual(await backend.get_volume(), 100)
        await backend.stop()
        ended.assert_not_called()
        self.assertEqual(positions, [0, 1200, 3500, 5000])

    async def test_backend_seek_clamps_raw_handoff_position(self):
        positions = []

        async def play(resource, position, started):
            positions.append(position)
            started()
            await asyncio.Future()

        player = Mock(play=play, position_ms=0)
        backend = QobuzSource("test", player, None)
        self.addAsyncCleanup(backend.stop)
        await backend.play("url", BackendTrackMetadata("1", duration_ms=5000))
        await backend.seek(5000)
        self.assertEqual(positions, [0, 4000])
        await backend.pause()
        await backend.seek(6000)
        self.assertEqual(player.position_ms, 4000)
        self.assertTrue(await backend.resume())
        await backend.seek(1234)
        self.assertEqual(positions, [0, 4000, 4000, 1234])

    async def test_failed_seek_reports_error_and_allows_new_play(self):
        async def play(resource, position, started):
            if position:
                raise DecoderError("No samples at the requested position")
            started()
            await asyncio.Future()

        player = Mock(play=play, position_ms=0)
        backend = QobuzSource("test", player, None)
        self.addAsyncCleanup(backend.stop)
        error = Mock()
        backend.on_playback_error(error)
        await backend.play("url", BackendTrackMetadata("1", duration_ms=5000))
        with self.assertLogs("loudness", "ERROR"):
            with self.assertRaises(DecoderError):
                await backend.seek(2000)
        error.assert_called_once_with("No samples at the requested position")
        self.assertEqual(await backend.get_state(), PlaybackState.ERROR)
        self.assertIsNone(backend._task)
        await backend.play("url", BackendTrackMetadata("1", duration_ms=5000))
        self.assertEqual(await backend.get_state(), PlaybackState.PLAYING)

    async def test_no_samples_error_contains_safe_position_context(self):
        device = Mock()
        fmt = PcmFormat(48000, 2, 16)
        resource = PlayableResource("https://example.invalid/?token=secret", duration_ms=5000)
        with patch("audio.pyav_decoder.decode", return_value=((fmt, b"") for _ in range(1))):
            with self.assertRaises(DecoderError) as caught:
                await AudioPlayer(device).play(resource, 5000, Mock())
        error = str(caught.exception)
        self.assertIn("offset=5000ms", error)
        self.assertIn("reported duration=5000ms", error)
        self.assertIn("discarded decoder blocks=1", error)
        self.assertNotIn("secret", error)
        device.open.assert_not_called()

    async def test_changed_or_unavailable_next_track(self):
        fmt = PcmFormat(44100, 2, 16)
        device = Mock(delay_frames=Mock(return_value=0), write=Mock(return_value=1))
        player = AudioPlayer(device)
        transition = Mock()

        def decode(uri, offset):
            if uri == "broken":
                raise DecoderError("unavailable")
            if uri == "different":
                yield PcmFormat(96000, 2, 32), bytes(8)
            else:
                yield fmt, bytes(4)
                if uri == "current":
                    if not release.wait(3):
                        raise TimeoutError("Test gate timed out")

        with patch("audio.pyav_decoder.decode", decode):
            for uri in ("different", "broken", "removed"):
                release = threading.Event()
                player.queue_next(PlayableResource(uri), transition)
                playing = asyncio.create_task(player.play(PlayableResource("current"), 0, Mock()))
                try:
                    await asyncio.wait_for(wait_for_preview(player), 2)
                    if uri == "removed":
                        self.assertIsNotNone(player._prepared)
                        player.clear_next()
                    self.assertIsNone(player._prepared)
                finally:
                    release.set()
                    await playing
                player.clear_next()
            transition.assert_not_called()
            self.assertEqual(device.write.call_count, 3)
            self.assertEqual(device.drain.call_count, 3)

    @unittest.skipUnless(shutil.which("flac") and ctypes.util.find_library("asound"),
                         "Install flac and libasound for the sample comparison")
    def test_exact_pcm(self):
        # Isolate libasound's process-wide cache from the user's configuration.
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp, "asound.conf")
            config.write_text("""
pcm.null { type null }
pcm.hw {
    @args [ CARD DEV ]
    @args.CARD { type string }
    @args.DEV { type integer }
    type file
    slave.pcm "null"
    file "out.raw"
    format "raw"
}
""")
            subprocess.run([sys.executable, str(Path(__file__).resolve()), "--capture"],
                           env=dict(os.environ, ALSA_CONFIG_PATH=str(config),
                                    PYTHONPATH=os.pathsep.join(filter(None, (
                                        str(Path(__file__).resolve().parents[1]),
                                        os.environ.get("PYTHONPATH"))))),
                           cwd=tmp, check=True, timeout=40)


async def wait_for_preview(player):
    while player._warming is None:
        await asyncio.sleep(0.001)
    await player._warming


async def capture():
    async def serve(request):
        if request.path == "/expired":
            raise web.HTTPForbidden()
        if request.path == "/range":
            return web.FileResponse("track.flac")
        return web.Response(body=encoded, content_type="audio/flac")

    http = web.Application()
    http.router.add_get("/{path}", serve)
    async with TestServer(http) as server:
        config = load_config(Path(__file__).resolve().parents[1] / "config.example/alsa.yaml")
        app = QobuzProxy(config)
        speaker = Speaker(config.speakers[0], Mock(), "test")
        app._speakers.append(speaker)
        with loudness_factory(app, "hw:LOUDNESS_TEST,0") as factory:
            speaker._backend = backend = await factory.create_from_config(
                speaker._build_component_config()
            )
        settings = load_dsp(Path(__file__).resolve().parents[1] / "config.example/dsp.yaml")
        settings.enabled = False
        settings.selected = "loudness"
        backend.player.pcm = DspOutput(backend.player.pcm, settings)
        fresh = str(server.make_url("/track"))
        refresh = AsyncMock(return_value=fresh)
        speaker._metadata_service = Mock(refresh_streaming_url=refresh)
        await backend.connect()
        await backend.set_volume(5)
        ended = asyncio.Event()
        backend.on_track_ended(ended.set)
        for rate, bits in [(44100, 16), (48000, 24), (88200, 24), (96000, 24),
                           (176400, 24), (192000, 24)]:
            raw = random.Random(rate).randbytes(rate * 2 * (bits // 8))
            def encode(data):
                return subprocess.run([
                    "flac", "--silent", "--stdout", "--force-raw-format", "--endian=little",
                    "--sign=signed", "--channels=2", f"--bps={bits}", f"--sample-rate={rate}",
                    f"--input-size={len(data)}", "-",
                ], input=data, capture_output=True, check=True).stdout

            encoded = encode(raw)
            ended.clear()
            url = str(server.make_url("/expired")) if bits == 16 else fresh
            await backend.play(url, BackendTrackMetadata(str(rate)))
            await asyncio.wait_for(ended.wait(), 5)
            actual = Path("out.raw").read_bytes()
            width = bits // 8
            expected = b"".join(
                bytes(4 - width) + raw[i:i+width] for i in range(0, len(raw), width)
            )
            if actual != expected or await backend.get_position() != 1000:
                raise AssertionError(f"Sample or position mismatch at {rate} Hz / {bits} bit")
            # Compare the original executable against exactly the same input.
            reference = AudioPlayer(AlsaPcm("hw:LOUDNESS_TEST,0"), decoder="flac")
            await reference.play(PlayableResource(fresh), 0, lambda: None)
            reference_expected = raw if bits == 16 else expected
            if Path("out.raw").read_bytes() != reference_expected:
                raise AssertionError("Reference decoder mismatch")

            # Seek off a FLAC block boundary on disk and over HTTP.
            Path("track.flac").write_bytes(encoded)
            offset = 337
            stride = 8
            suffix = expected[(rate * offset // 1000) * stride:]
            for uri in ("track.flac", str(server.make_url("/range")), fresh):
                await backend.player.play(PlayableResource(uri), offset, lambda: None)
                if Path("out.raw").read_bytes() != suffix:
                    raise AssertionError(f"Seek mismatch at {rate} Hz from {uri}")
            if rate == 44100:
                # A real one-second FLAC has no playable sample at exactly EOF.
                try:
                    await backend.player.play(PlayableResource(fresh, duration_ms=1000), 1000, lambda: None)
                except DecoderError as exc:
                    if "offset=1000ms" not in str(exc):
                        raise AssertionError("Expected contextual EOF error") from exc
                else:
                    raise AssertionError("Expected seek at EOF to fail")
            # Split one signal off a FLAC block boundary. The null sink runs
            # faster than real time, so hold a write until prefetch completes.
            split = (rate // 3 + 17) * 2 * (bits // 8)
            encoded = encode(raw[:split])
            Path("track.flac").write_bytes(encode(raw[split:]))
            release = threading.Event()
            original = backend.player.pcm.write
            writes = 0

            def paced(data):
                nonlocal writes
                writes += 1
                if writes == 3 and not release.wait(4):
                    raise TimeoutError("Prefetch stalled")
                return original(data)

            joined = Mock()
            backend.on_next_track_started(joined)
            ended.clear()
            with patch.object(backend.player.pcm, "write", paced):
                try:
                    await backend.play(fresh, BackendTrackMetadata("a", duration_ms=334))
                    await backend.set_next_track(str(server.make_url("/range")),
                                                 BackendTrackMetadata("b", duration_ms=666), 20)
                    await asyncio.wait_for(wait_for_preview(backend.player), 3)
                finally:
                    release.set()
                await asyncio.wait_for(ended.wait(), 5)
            joined.assert_called_once()
            if Path("out.raw").read_bytes() != expected:
                raise AssertionError(f"Gapless mismatch at {rate} Hz / {bits} bit")
            encoded = encode(raw)
            if bits == 16:
                # Confirm the real renderer writes the full 32-bit DSP result,
                # rather than rounding to the original 16-bit sample width.
                from audio.eq import EqStream
                settings.enabled = True
                ended.clear()
                await backend.play(fresh, BackendTrackMetadata("eq16"))
                await asyncio.wait_for(ended.wait(), 5)
                wet = EqStream(PcmFormat(rate, 2, 32), settings.profiles, "loudness").process(expected, "loudness")
                if Path("out.raw").read_bytes() != wet:
                    raise AssertionError("16-bit source with 32-bit DSP capture mismatch")
                if not any(wet[0::4]):
                    raise AssertionError("DSP unexpectedly discarded the extra precision")
                settings.enabled = False
            print(f"Exact S32 ALSA capture, seek and gapless join: {rate} Hz / {bits} bit source")
        # Interrupt a live decoder after its first write. The next
        # play must acquire the output and must be the only one reporting EOF.
        ended.clear()
        await backend.play(fresh, BackendTrackMetadata("skip"))
        await asyncio.wait_for(backend.stop(), 3)
        if ended.is_set():
            raise AssertionError("Stop incorrectly reported natural completion")
        await backend.play(fresh, BackendTrackMetadata("replacement"))
        await asyncio.wait_for(ended.wait(), 5)
        if Path("out.raw").read_bytes() != expected:
            raise AssertionError("Replacement audio corrupted after skip")
        settings.enabled = True
        ended.clear()
        await backend.play(fresh, BackendTrackMetadata("eq"))
        await asyncio.wait_for(ended.wait(), 5)
        from audio.eq import EqStream
        wet = EqStream(PcmFormat(rate, 2, 32), settings.profiles, "loudness").process(expected, "loudness")
        if wet == expected or Path("out.raw").read_bytes() != wet:
            raise AssertionError("Enabled DSP capture mismatch")
        settings.enabled = False
        ended.clear()
        await backend.play(fresh, BackendTrackMetadata("dry"))
        await asyncio.wait_for(ended.wait(), 5)
        if Path("out.raw").read_bytes() != expected:
            raise AssertionError("DSP bypass capture mismatch")
        refresh.assert_awaited_once_with("44100")
        await backend.disconnect()


if __name__ == "__main__" and sys.argv[1:] == ["--capture"]:
    asyncio.run(capture())
