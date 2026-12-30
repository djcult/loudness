import asyncio
from pathlib import Path
import ctypes.util
import os
import subprocess
import threading
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from audio.dsp import load_dsp
from audio.player import PlayableResource
from control_model import Action, Status
from capture import CaptureLoop, CaptureSettings, SoftvolRoute, capture_settings, load_capture
from player_control import PlayerController, QobuzMediaSource
from sources import SourceManager


class ConfigTest(unittest.TestCase):
    def test_example_command_and_format(self):
        settings = load_capture(Path("config.example/capture.yaml"))["fm1"]
        self.assertEqual(settings.command("hw:Interface,0"),
                         ("alsaloop", "-C", "hw:FM1,0", "-P", "hw:Interface,0",
                          "-r", "44100", "-c", "2", "-f", "S16_LE", "-t", "20000"))
        self.assertEqual(settings.audio_format.bits_per_sample, 16)

    def test_invalid_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "capture.yaml"
            for body in ("capture_device: default",
                         "capture_device: hw:FM1,0\nchannels: true",
                         "capture_device: hw:FM1,0\nformat: FLOAT_LE",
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

    def test_softvol_config_scoped_and_gain_set_before_live_input(self):
        settings = CaptureSettings("hw:FM1,0", gain_db=3.0)
        route = SoftvolRoute(settings, "hw:CARD=Interface,DEV=0")
        with patch("capture.subprocess.run", return_value=Mock(returncode=0)) as run:
            route.prepare()
            try:
                config = Path(route.env["ALSA_CONFIG_PATH"])
                contents = config.read_text()
                self.assertIn("type softvol", contents)
                self.assertIn('slave.pcm "hw:CARD=Interface,DEV=0"', contents)
                self.assertIn('card "Interface"', contents)
                self.assertIn("max_dB 6.0", contents)
                self.assertEqual(run.call_args_list[0].args[0][-1], "/dev/zero")
                self.assertEqual(run.call_args_list[1].args[0],
                                 ("amixer", "-c", "Interface", "cset",
                                  "name='Loudness Capture Gain Playback Volume'", "330"))
                self.assertEqual(run.call_args_list[0].kwargs["env"], route.env)
                self.assertEqual(run.call_args_list[1].kwargs["env"], route.env)
            finally:
                route.close()
            self.assertFalse(config.exists())

    @unittest.skipUnless(ctypes.util.find_library("asound") and Path("/usr/share/alsa/alsa.conf").exists(),
                         "Requires ALSA library and system configuration")
    def test_generated_config_parses_with_libasound(self):
        route = SoftvolRoute(CaptureSettings("hw:FM1,0", gain_db=3), "hw:Interface,0")
        with patch("capture.subprocess.run", return_value=Mock(returncode=0)), patch.dict(
                os.environ, {"ALSA_CONFIG_PATH": "/usr/share/alsa/alsa.conf"}):
            route.prepare()
        try:
            subprocess.run([sys.executable, "-c",
                            "import ctypes; lib=ctypes.CDLL('libasound.so.2'); "
                            "assert lib.snd_config_update() >= 0"],
                           env=route.env, check=True)
        finally:
            route.close()

    def test_softvol_prepare_failure_cleans_config(self):
        route = SoftvolRoute(CaptureSettings("hw:FM1,0", gain_db=3), "hw:Interface,0")
        with patch("capture.subprocess.run", return_value=Mock(returncode=1, stderr=b"failure")):
            with self.assertRaises(RuntimeError):
                route.prepare()
        self.assertIsNone(route.env)
        self.assertIsNone(route.directory)


class CaptureTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.input = CaptureLoop(CaptureSettings("hw:FM1,0"), "hw:Interface,0")
        self.addAsyncCleanup(self.input.stop)
        self.command = patch.object(CaptureSettings, "command", return_value=(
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
            self.assertIsNone(self.input.process)
            started()
            events.append("radio started")
            try:
                await asyncio.Future()
            finally:
                events.append("radio stopped")

        manager = SourceManager(Mock(), {"a": PlayableResource("url")},
                                stop_qobuz, lambda: session, capture_devices={"fm1": self.input})
        self.addAsyncCleanup(manager.shutdown)
        manager.radio_player = Mock(play=radio)
        self.assertTrue((await manager.select_capture("fm1")).accepted)
        self.assertEqual(events, ["qobuz stopped"])
        first = self.input.process
        await manager.select_capture("fm1")
        self.assertIs(first, self.input.process)
        await manager.capture_transport(Action.PAUSE)
        self.assertIsNotNone(first.returncode)
        self.assertEqual(self.input.status, Status.PAUSED)
        await manager.capture_transport(Action.PLAY)
        second = self.input.process
        self.assertIsNot(second, first)
        self.assertFalse((await manager.capture_transport(Action.NEXT)).accepted)
        await manager.select_radio("a")
        await asyncio.sleep(0)
        self.assertIsNotNone(second.returncode)
        self.assertEqual(events[-1], "radio started")
        await manager.select_capture("fm1")
        self.assertEqual(events[-2:], ["radio stopped", "qobuz stopped"])
        third = self.input.process
        self.assertTrue(await manager.remote_play(manager.epoch, session, lambda: True))
        self.assertIsNotNone(third.returncode)
        self.assertTrue(manager.qobuz_allowed())
        await manager.select_capture("fm1")
        last = self.input.process
        await manager.shutdown()
        self.assertIsNotNone(last.returncode)

    async def test_switch_between_named_devices_reaps_previous_child(self):
        other = CaptureLoop(CaptureSettings("hw:Line,0", name="Line in"), "hw:Interface,0")
        manager = SourceManager(Mock(), {}, AsyncMock(),
                                capture_devices={"fm1": self.input, "line": other})
        self.addAsyncCleanup(manager.shutdown)
        player = PlayerController(manager, QobuzMediaSource(manager, Mock(get_controller=Mock(return_value=None)), lambda: None))
        from console import Console
        console = Console(player)
        await console.command("fm1")
        first = self.input.process
        await console.command("capture line")
        self.assertIsNotNone(first.returncode)
        self.assertIsNone(self.input.process)
        self.assertIsNotNone(other.process)
        self.assertEqual(player.get_state().active.track.title, "Line in")
        self.assertEqual(player.get_state().active.current_item_id, "line")
        second = other.process
        self.assertFalse((await player.select_source("capture", "unknown")).accepted)
        self.assertIs(other.process, second)
        await console.command("fm1")
        self.assertIsNotNone(second.returncode)
        self.assertIsNone(other.process)

    async def test_zero_gain_bypasses_setup_and_gain_routes_using_private_config(self):
        with patch("capture.SoftvolRoute.prepare") as prepare:
            self.assertTrue((await self.input.start()).accepted)
            prepare.assert_not_called()
            self.mock_command.assert_called_with("hw:Interface,0")
        await self.input.stop()
        gained = CaptureLoop(CaptureSettings("hw:FM1,0", gain_db=3), "hw:Interface,0")
        self.addAsyncCleanup(gained.stop)
        with patch("capture.subprocess.run", return_value=Mock(returncode=0)) as run:
            self.assertTrue((await gained.start()).accepted)
            self.mock_command.assert_called_with(SoftvolRoute.PCM)
            path = Path(gained.gain_route.env["ALSA_CONFIG_PATH"])
            self.assertTrue(path.exists())
            self.assertEqual(run.call_count, 2)
            await gained.stop()
            self.assertFalse(path.exists())

    async def test_cancel_gain_setup_joins_helper_and_removes_config(self):
        gained = CaptureLoop(CaptureSettings("hw:FM1,0", gain_db=3), "hw:Interface,0")
        self.addAsyncCleanup(gained.stop)
        started = threading.Event()
        release = threading.Event()
        configs = []
        def run(*args, **kwargs):
            configs.append(Path(kwargs["env"]["ALSA_CONFIG_PATH"]))
            started.set()
            release.wait(2)
            return Mock(returncode=0)
        with patch("capture.subprocess.run", side_effect=run):
            task = asyncio.create_task(gained.start())
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNone(gained.gain_route)
        self.assertIsNone(gained.process)
        self.assertTrue(all(not path.exists() for path in configs))
        self.mock_command.assert_not_called()

    async def test_gain_failure_does_not_start_unadjusted_loop(self):
        gained = CaptureLoop(CaptureSettings("hw:FM1,0", gain_db=3), "hw:Interface,0")
        self.addAsyncCleanup(gained.stop)
        with patch("capture.subprocess.run", return_value=Mock(returncode=1, stderr=b"busy")):
            result = await gained.start()
        self.assertFalse(result.accepted)
        self.assertEqual(gained.status, Status.ERROR)
        self.assertIsNone(gained.process)
        self.assertIsNone(gained.gain_route)
        self.mock_command.assert_not_called()

    async def test_stale_takeover_restores_live_input(self):
        session = object()
        manager = SourceManager(Mock(), {}, AsyncMock(), lambda: session, capture_devices={"fm1": self.input})
        self.addAsyncCleanup(manager.shutdown)
        await manager.select_capture("fm1")
        process = self.input.process
        self.assertFalse(await manager.remote_play(manager.epoch - 1, session, lambda: True))
        self.assertIs(self.input.process, process)
        validity = iter((True, False))
        self.assertFalse(await manager.remote_play(manager.epoch, session, lambda: next(validity)))
        self.assertIsNotNone(process.returncode)
        self.assertIsNot(process, self.input.process)
        self.assertEqual(manager.active, "capture")
        self.assertEqual(self.input.status, Status.PLAYING)

    async def test_exit_and_restart(self):
        self.mock_command.return_value = (sys.executable, "-c", "import sys; sys.exit(1)")
        result = await self.input.start()
        self.assertFalse(result.accepted)
        self.assertEqual(self.input.status, Status.ERROR)
        self.mock_command.return_value = (sys.executable, "-c", "import time; time.sleep(60)")
        self.assertTrue((await self.input.start()).accepted)
        process = self.input.process
        process.kill()
        await asyncio.wait_for(self.input.monitor, 2)
        self.assertEqual(self.input.status, Status.ERROR)

    async def test_missing_binary_and_cancelled_start(self):
        self.mock_command.return_value = ("/nonexistent/alsaloop",)
        self.assertFalse((await self.input.start()).accepted)
        self.assertEqual(self.input.status, Status.ERROR)
        self.mock_command.return_value = (sys.executable, "-c", "import time; time.sleep(60)")
        task = asyncio.create_task(self.input.start())
        while self.input.process is None:
            await asyncio.sleep(.01)
        process = self.input.process
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNotNone(process.returncode)
        self.assertIsNone(self.input.process)

    async def test_controller_state_and_dsp_bypass(self):
        dsp = load_dsp(Path("config.example/dsp.yaml"))
        dsp.enabled = True
        manager = SourceManager(Mock(), {}, AsyncMock(), dsp=dsp, capture_devices={"fm1": self.input})
        self.addAsyncCleanup(manager.shutdown)
        service = Mock(get_controller=Mock(return_value=None))
        player = PlayerController(manager, QobuzMediaSource(manager, service, lambda: None))
        self.assertIn("capture", player.get_state().sources)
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
        self.assertNotIn("capture", player.get_state().sources)
        self.assertFalse((await player.select_source("fm1")).accepted)
        manager.stop_qobuz.assert_not_awaited()
