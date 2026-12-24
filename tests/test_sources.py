import asyncio
import shutil
import subprocess
import tempfile

from aiohttp import web
from aiohttp.test_utils import TestServer
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock

from qobuz_proxy.backends import BackendTrackMetadata, PlaybackState
from audio.player import AudioPlayer, PlayableResource
from qobuz import QobuzSource
from sources import SourceManager, load_stations
from control_model import Action, CommandResult
from player_control import PlayerController, QobuzMediaSource


class SourcesTest(unittest.IsolatedAsyncioTestCase):
    async def test_exclusive_switch_and_routing(self):
        events = []
        playing = asyncio.Event()
        ended = asyncio.Event()
        async def stream(resource, offset, started):
            events.append(resource.title)
            playing.set()
            started()
            try:
                await asyncio.Future()
            finally:
                events.append("closed")
                ended.set()

        qplayer = Mock(play=stream, decoder="pyav", position_ms=0)
        qobuz = QobuzSource("test", qplayer, None)
        async def stop_qobuz():
            self.assertFalse(manager.qobuz_allowed())
            await qobuz.stop()
        manager = SourceManager(Mock(), {
            "a": PlayableResource("https://example.invalid/a", title="A", is_live=True),
            "b": PlayableResource("https://example.invalid/b", title="B", is_live=True),
        }, stop_qobuz)
        manager.radio_player = Mock(play=stream)
        qobuz.allowed = manager.qobuz_allowed
        command = AsyncMock(return_value=CommandResult(True))
        service = Mock(get_controller=Mock(return_value=None), transport=command)
        manager.renderer_session = lambda: "session"
        control = PlayerController(manager, QobuzMediaSource(manager, service, lambda: qobuz))
        try:
            await qobuz.play("url", BackendTrackMetadata("1", title="Q"))
            playing.clear()
            await control.select_source("radio", "a")
            await asyncio.wait_for(playing.wait(), 1)
            self.assertEqual(events, ["Q", "closed", "A"])
            self.assertEqual(await qobuz.get_state(), PlaybackState.STOPPED)
            with self.assertRaisesRegex(RuntimeError, "not selected"):
                await qobuz.play("late", BackendTrackMetadata("2"))
            self.assertFalse(await qobuz.resume())
            self.assertFalse(await qobuz.set_next_track("url", BackendTrackMetadata("3")))
            await qobuz.stop()
            self.assertFalse(manager.radio_task.done())
            playing.clear()
            await control.next()
            await asyncio.wait_for(playing.wait(), 1)
            self.assertEqual(events[-2:], ["closed", "B"])
            command.assert_not_called()
            await control.pause()
            self.assertIsNone(manager.radio_task)
            playing.clear()
            await control.play()
            await asyncio.wait_for(playing.wait(), 1)
            await control.select_source("qobuz")
            self.assertTrue(manager.qobuz_allowed())
            self.assertEqual(events[-2:], ["B", "closed"])
            await control.next()
            command.assert_awaited_once_with(Action.NEXT, None)
            await qobuz.play("url", BackendTrackMetadata("4", title="Q2"))
            self.assertEqual(events[-1], "Q2")
        finally:
            await manager.shutdown()
            await qobuz.stop()

    async def test_stop_failure_never_starts_radio(self):
        manager = SourceManager(Mock(), {"a": PlayableResource("url")},
                                AsyncMock(side_effect=RuntimeError("stop failure")))
        manager.radio_player = Mock(play=AsyncMock())
        with self.assertRaises(RuntimeError):
            await manager.select_radio("a")
        self.assertFalse(manager.qobuz_allowed())
        self.assertIsNone(manager.radio_task)
        await manager.select_qobuz()
        self.assertTrue(manager.qobuz_allowed())

    def test_presets(self):
        stations = load_stations(Path(__file__).resolve().parents[1] / "config.example/radio.yaml")
        self.assertEqual(list(stations), ["lounge", "salad", "radiotrance", "lapfox", "bfm", "isekoi", "nts1", "nts2"])
        self.assertTrue(all(s.is_live and not s.seekable for s in stations.values()))
        self.assertTrue(all(s.artwork_url.startswith("https://") for s in stations.values()))
        self.assertNotEqual(stations["nts1"].uri, stations["nts2"].uri)
        self.assertEqual(stations["salad"].buffer_seconds, 10)
        self.assertTrue(all(s.buffer_seconds == 0 for key, s in stations.items() if key != "salad"))

    def test_station_buffer_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "radio.yaml"
            base = "stations:\n  test:\n    name: Test\n    url: https://example.invalid/stream\n"
            for extra, expected in (("", 0), ("    buffer_seconds: 0\n", 0),
                                    ("    buffer_seconds: 2.5\n", 2.5)):
                path.write_text(base + extra)
                self.assertEqual(load_stations(path)["test"].buffer_seconds, expected)
            for bad in ("-1", "61", "true", "null", "'10'", ".nan", ".inf"):
                path.write_text(base + f"    buffer_seconds: {bad}\n")
                with self.assertRaisesRegex(ValueError, "buffer_seconds"):
                    load_stations(path)

    def test_optional_station_artwork(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "radio.yaml"
            base = "stations:\n  test:\n    name: Test\n    url: https://example.invalid/stream\n"
            for extra in ("", "    image_url: null\n", '    image_url: ""\n'):
                path.write_text(base + extra)
                self.assertEqual(load_stations(path)["test"].artwork_url, "")
            path.write_text(base + "    image_url: https://example.invalid/logo.png\n")
            self.assertEqual(load_stations(path)["test"].artwork_url,
                             "https://example.invalid/logo.png")
            for bad in ("false", "42", "file:///tmp/logo", "https://", "'not a URL'"):
                path.write_text(base + f"    image_url: {bad}\n")
                with self.assertRaisesRegex(ValueError, "image_url"):
                    load_stations(path)

    @unittest.skipUnless(shutil.which("ffmpeg"), "Install ffmpeg for radio codec tests")
    async def test_real_http_radio_decoding(self):
        # Exercise the same decoder and PCM contract used for Qobuz. Finite
        # HTTP fixtures stand in for radio streams without using the internet.
        class Output:
            def __init__(self):
                self.format = None
                self.samples = 0
                self.formats = []

            def open(self, fmt):
                if self.format:
                    raise AssertionError("Overlapping PCM ownership")
                self.format = fmt
                self.formats.append(fmt)

            def write(self, data):
                fmt = self.format
                frames = len(data) // (fmt.channels * fmt.bits_per_sample // 8)
                self.samples += frames
                return frames

            def delay_frames(self): return 0
            def drain(self): pass
            def drop(self): pass
            def close(self): self.format = None

        streams = {}
        for codec, container, mime in [("libmp3lame", "mp3", "audio/mpeg"),
                                        ("libvorbis", "ogg", "audio/ogg"),
                                        ("flac", "flac", "audio/flac")]:
            streams[container] = (subprocess.check_output([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000:duration=0.3", "-ac", "2",
                "-c:a", codec, "-f", container, "-"
            ]), mime)

        async def serve(request):
            data, mime = streams[request.match_info["codec"]]
            return web.Response(body=data, content_type=mime)

        app = web.Application()
        app.router.add_get("/{codec}", serve)
        async with TestServer(app) as server:
            pcm = Output()
            manager = SourceManager(pcm, {
                codec: PlayableResource(str(server.make_url("/" + codec)), title=codec,
                                        is_live=True, seekable=False)
                for codec in streams
            }, AsyncMock())
            try:
                for codec in streams:
                    before = pcm.samples
                    await manager.select_radio(codec)
                    await asyncio.wait_for(manager.radio_task, 4)
                    self.assertGreater(pcm.samples - before, 10000, codec)
                    self.assertIsNone(pcm.format)
                self.assertEqual([fmt.sample_rate for fmt in pcm.formats], [48000] * 3)
                manager.stop_qobuz.assert_awaited_once()
            finally:
                await manager.shutdown()
