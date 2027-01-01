import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from audio.dsp import load_dsp
from audio.player import PlayableResource
from control_model import Action, Status
from capture import CaptureSettings, capture_settings, load_capture
from audio.capture_input import PyavCapture
from player_control import PlayerController, QobuzMediaSource
from sources import SourceManager


class ConfigTest(unittest.TestCase):
    def test_example_defaults_and_format(self):
        settings = load_capture(Path("config.example/capture.yaml"))["fm1"]
        self.assertEqual(settings.backend, "pyav")
        self.assertEqual(settings.latency_us, 20000)
        self.assertEqual(settings.audio_format.bits_per_sample, 16)

    def test_invalid_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "capture.yaml"
            for body in ("capture_device: default",
                         "capture_device: hw:FM1,0\nchannels: true",
                         "capture_device: hw:FM1,0\nformat: FLOAT_LE",
                         "capture_device: hw:FM1,0\nbackend: alsaloop",
                         "capture_device: hw:FM1,0\nformat: S24_LE",
                         "capture_device: hw:FM1,0\nchannels: 3",
                         "capture_device: hw:FM1,0\ngain_db: true",
                         "capture_device: hw:FM1,0\ngain_db: .nan",
                         "capture_device: hw:FM1,0\ngain_db: 7",
                         "capture_device: hw:FM1,0\ngain_db: 0.15"):
                path.write_text("devices:\n  fm1:\n    " + body.replace("\n", "\n    "))
                with self.assertRaises(ValueError):
                    load_capture(path)
            for name in ("radio", "capture", "play", "Bad", "'two words'"):
                path.write_text(f"devices:\n  {name}: {{capture_device: 'hw:FM1,0'}}\n")
                with self.assertRaises(ValueError):
                    load_capture(path)

    def test_optional_config_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            default = Path(tmp) / "capture.yaml"
            other = Path(tmp) / "override.yaml"
            self.assertEqual(capture_settings(default), {})
            with self.assertRaises(FileNotFoundError):
                capture_settings(default, other)
            default.write_text("devices:\n  fm1: {capture_device: 'hw:FM1,0'}\n")
            other.write_text("devices:\n  line: {capture_device: 'hw:Line,0', gain_db: 3.0}\n")
            self.assertEqual(list(capture_settings(default)), ["fm1"])
            self.assertEqual(capture_settings(default, other)["line"].gain_db, 3.0)


class CaptureTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pcm = Mock()
        self.input = PyavCapture(CaptureSettings("hw:FM1,0"), self.pcm)
        def blocks(settings):
            while True:
                yield b"\x00\x00" * settings.channels * 8
        self.mock_blocks = patch("audio.capture_input.capture_blocks", side_effect=blocks)
        self.mock_blocks.start()
        self.addCleanup(self.mock_blocks.stop)
        self.addAsyncCleanup(self.input.stop)

    async def wait_playing(self, capture):
        async def wait():
            while capture.status is Status.LOADING:
                await asyncio.sleep(.001)
        await asyncio.wait_for(wait(), 2)
        self.assertEqual(capture.status, Status.PLAYING)

    async def test_handover_pause_resume_shutdown_and_dsp(self):
        session = object()
        dsp = load_dsp(Path("config.example/dsp.yaml"))
        manager = SourceManager(self.pcm, {"a": PlayableResource("url")}, AsyncMock(),
                                lambda: session, dsp, {"fm1": self.input})
        self.addAsyncCleanup(manager.shutdown)
        async def radio(resource, offset, started):
            self.assertIsNone(self.input.task)
            started()
            await asyncio.Future()
        manager.radio_player = Mock(play=radio)
        player = PlayerController(manager, QobuzMediaSource(manager, Mock(get_controller=Mock(return_value=None)), lambda: None))
        from console import Console
        console = Console(player)
        await console.command("device fm1")
        await self.wait_playing(self.input)
        first = self.input.task
        await manager.select_capture("fm1")
        self.assertIs(first, self.input.task)
        self.assertEqual(player.get_state().active.track.title, "Live input")
        self.assertTrue((await player.set_dsp(enabled=True)).accepted)
        self.assertTrue(player.get_state().dsp_enabled)
        await manager.capture_transport(Action.PAUSE)
        self.assertTrue(first.done())
        self.assertEqual(self.input.status, Status.PAUSED)
        self.pcm.close.assert_called_once()
        await manager.capture_transport(Action.PLAY)
        await self.wait_playing(self.input)
        second = self.input.task
        self.assertFalse((await manager.capture_transport(Action.NEXT)).accepted)
        await manager.select_radio("a")
        await asyncio.sleep(0)
        self.assertTrue(second.done())
        self.assertEqual(manager.radio_status, Status.PLAYING)
        await manager.select_capture("fm1")
        await self.wait_playing(self.input)
        third = self.input.task
        self.assertTrue(await manager.remote_play(manager.epoch, session, lambda: True))
        self.assertTrue(third.done())
        self.assertTrue(manager.qobuz_allowed())

    async def test_switch_devices_and_stale_takeover(self):
        session = object()
        other = PyavCapture(CaptureSettings("hw:Line,0", name="Line in"), self.pcm)
        manager = SourceManager(self.pcm, {}, AsyncMock(), lambda: session,
                                capture_devices={"fm1": self.input, "line": other})
        self.addAsyncCleanup(manager.shutdown)
        await manager.select_capture("fm1")
        await self.wait_playing(self.input)
        first = self.input.task
        await manager.select_capture("line")
        self.assertTrue(first.done())
        await self.wait_playing(other)
        second = other.task
        self.assertFalse(await manager.remote_play(manager.epoch - 1, session, lambda: True))
        self.assertIs(second, other.task)
        validity = iter((True, False))
        self.assertFalse(await manager.remote_play(manager.epoch, session, lambda: next(validity)))
        self.assertTrue(second.done())
        await self.wait_playing(other)
        self.assertEqual(manager.active, "capture")

    async def test_capture_gain_and_pcm_format(self):
        import numpy as np
        pcm = Mock()
        capture = PyavCapture(CaptureSettings("hw:FM1,0", gain_db=3), pcm)
        self.addAsyncCleanup(capture.stop)
        with patch("audio.capture_input.capture_blocks",
                   return_value=iterable_blocks(np.array([1000, -1000], dtype="<i2").tobytes())):
            await capture.start()
            await self.wait_playing(capture)
            await capture.stop()
        self.assertEqual(pcm.open.call_args.args[0].bits_per_sample, 32)
        samples = np.frombuffer(pcm.write.call_args.args[0], dtype="<i4")
        self.assertAlmostEqual(samples[0], 1000 * 65536 * 10**.15, delta=1)
        self.assertEqual(samples[1], -samples[0])

    async def test_not_enabled_is_opt_in(self):
        manager = SourceManager(Mock(), {}, AsyncMock())
        player = PlayerController(manager, QobuzMediaSource(manager, Mock(get_controller=Mock(return_value=None)), lambda: None))
        self.assertNotIn("capture", player.get_state().sources)
        self.assertFalse((await player.select_source("fm1")).accepted)
        manager.stop_qobuz.assert_not_awaited()


def iterable_blocks(data):
    while True:
        yield data
