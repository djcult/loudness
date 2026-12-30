import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from audio.dsp import load_dsp
from audio.player import PlayableResource
from control_model import Action, Status
from fm1 import Fm1Loop, Fm1Settings, load_fm1
from player_control import PlayerController, QobuzMediaSource
from sources import SourceManager


class ConfigTest(unittest.TestCase):
    def test_example_command_and_format(self):
        settings = load_fm1(Path("config.example/fm1.yaml"))
        self.assertEqual(settings.command("hw:Interface,0"),
                         ("alsaloop", "-C", "hw:FM1,0", "-P", "hw:Interface,0",
                          "-r", "44100", "-c", "2", "-f", "S16_LE", "-t", "20000"))
        self.assertEqual(settings.audio_format.bits_per_sample, 16)

    def test_invalid_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fm1.yaml"
            for body in ("capture_device: default", "capture_device: hw:FM1,0\nchannels: true",
                         "capture_device: hw:FM1,0\nformat: FLOAT_LE"):
                path.write_text(body)
                with self.assertRaises(ValueError):
                    load_fm1(path)


class Fm1Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fm1 = Fm1Loop(Fm1Settings("hw:FM1,0"), "hw:Interface,0")
        self.addAsyncCleanup(self.fm1.stop)
        self.command = patch.object(Fm1Settings, "command", return_value=(
            sys.executable, "-c", "import time; time.sleep(60)"))
        self.mock_command = self.command.start()
        self.addCleanup(self.command.stop)

    async def test_handover_pause_resume_and_shutdown(self):
        events = []
        session = object()

        async def stop_qobuz():
            self.assertFalse(manager.qobuz_allowed())
            events.append("qobuz stopped")

        async def radio(resource, offset, started):
            self.assertIsNone(self.fm1.process)
            started()
            events.append("radio started")
            try:
                await asyncio.Future()
            finally:
                events.append("radio stopped")

        manager = SourceManager(Mock(), {"a": PlayableResource("url")},
                                stop_qobuz, lambda: session, fm1=self.fm1)
        self.addAsyncCleanup(manager.shutdown)
        manager.radio_player = Mock(play=radio)
        self.assertTrue((await manager.select_fm1()).accepted)
        self.assertEqual(events, ["qobuz stopped"])
        first = self.fm1.process
        await manager.select_fm1()
        self.assertIs(first, self.fm1.process)
        await manager.fm1_transport(Action.PAUSE)
        self.assertIsNotNone(first.returncode)
        self.assertEqual(self.fm1.status, Status.PAUSED)
        await manager.fm1_transport(Action.PLAY)
        second = self.fm1.process
        self.assertIsNot(second, first)
        self.assertFalse((await manager.fm1_transport(Action.NEXT)).accepted)
        await manager.select_radio("a")
        await asyncio.sleep(0)
        self.assertIsNotNone(second.returncode)
        self.assertEqual(events[-1], "radio started")
        await manager.select_fm1()
        self.assertEqual(events[-2:], ["radio stopped", "qobuz stopped"])
        third = self.fm1.process
        self.assertTrue(await manager.remote_play(manager.epoch, session, lambda: True))
        self.assertIsNotNone(third.returncode)
        self.assertTrue(manager.qobuz_allowed())
        await manager.select_fm1()
        last = self.fm1.process
        await manager.shutdown()
        self.assertIsNotNone(last.returncode)

    async def test_stale_takeover_restores_live_input(self):
        session = object()
        manager = SourceManager(Mock(), {}, AsyncMock(), lambda: session, fm1=self.fm1)
        self.addAsyncCleanup(manager.shutdown)
        await manager.select_fm1()
        process = self.fm1.process
        self.assertFalse(await manager.remote_play(manager.epoch - 1, session, lambda: True))
        self.assertIs(self.fm1.process, process)
        validity = iter((True, False))
        self.assertFalse(await manager.remote_play(manager.epoch, session, lambda: next(validity)))
        self.assertIsNotNone(process.returncode)
        self.assertIsNot(process, self.fm1.process)
        self.assertEqual(manager.active, "fm1")
        self.assertEqual(self.fm1.status, Status.PLAYING)

    async def test_exit_and_restart(self):
        self.mock_command.return_value = (sys.executable, "-c", "import sys; sys.exit(1)")
        result = await self.fm1.start()
        self.assertFalse(result.accepted)
        self.assertEqual(self.fm1.status, Status.ERROR)
        self.mock_command.return_value = (sys.executable, "-c", "import time; time.sleep(60)")
        self.assertTrue((await self.fm1.start()).accepted)
        process = self.fm1.process
        process.kill()
        await asyncio.wait_for(self.fm1.monitor, 2)
        self.assertEqual(self.fm1.status, Status.ERROR)

    async def test_missing_binary_and_cancelled_start(self):
        self.mock_command.return_value = ("/nonexistent/alsaloop",)
        self.assertFalse((await self.fm1.start()).accepted)
        self.assertEqual(self.fm1.status, Status.ERROR)
        self.mock_command.return_value = (sys.executable, "-c", "import time; time.sleep(60)")
        task = asyncio.create_task(self.fm1.start())
        while self.fm1.process is None:
            await asyncio.sleep(.01)
        process = self.fm1.process
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNotNone(process.returncode)
        self.assertIsNone(self.fm1.process)

    async def test_controller_state_and_dsp_bypass(self):
        dsp = load_dsp(Path("config.example/dsp.yaml"))
        dsp.enabled = True
        manager = SourceManager(Mock(), {}, AsyncMock(), dsp=dsp, fm1=self.fm1)
        self.addAsyncCleanup(manager.shutdown)
        service = Mock(get_controller=Mock(return_value=None))
        player = PlayerController(manager, QobuzMediaSource(manager, service, lambda: None))
        self.assertIn("fm1", player.get_state().sources)
        await player.select_source("fm1")
        state = player.get_state()
        self.assertEqual(state.active.status, Status.PLAYING)
        self.assertEqual(state.active.track.id, "fm1")
        self.assertEqual(state.active.capabilities, frozenset({Action.PLAY, Action.PAUSE}))
        self.assertFalse(state.dsp_enabled)
        self.assertFalse((await player.set_dsp(enabled=False)).accepted)
        self.assertTrue(dsp.enabled)
        await player.select_source("qobuz")
        self.assertTrue(player.get_state().dsp_enabled)

    async def test_not_enabled_is_opt_in(self):
        manager = SourceManager(Mock(), {}, AsyncMock())
        service = Mock(get_controller=Mock(return_value=None))
        player = PlayerController(manager, QobuzMediaSource(manager, service, lambda: None))
        self.assertNotIn("fm1", player.get_state().sources)
        self.assertFalse((await player.select_source("fm1")).accepted)
        manager.stop_qobuz.assert_not_awaited()
