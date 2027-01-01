import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from audio.player import PlayableResource
from console import Console
from control_model import Action, Status
from player_control import PlayerController, QobuzMediaSource
from sources import SourceManager, load_stations


class RuntimeRadioTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "radio.yaml"
        self.original = "# Keep this comment\nstations:\n  old:\n    name: Old Radio\n    url: https://example.org/old\n    buffer_seconds: 10\n"
        self.config.write_text(self.original)
        self.session = object()
        self.manager = SourceManager(Mock(), load_stations(self.config), AsyncMock(),
                                     lambda: self.session, radio_config=self.config)
        self.addAsyncCleanup(self.manager.shutdown)
        self.played = []
        async def play(resource, offset, started):
            self.played.append(resource)
            started()
            await asyncio.Future()
        self.manager.radio_player = Mock(play=play)
        self.player = PlayerController(self.manager, QobuzMediaSource(
            self.manager, Mock(get_controller=Mock(return_value=None)), lambda: None))
        self.console = Console(self.player)
        self.url = "https://example.org/Stream.FLAC?Token=AbCd"

    async def test_runtime_preserves_case_pause_resume_and_preset_list(self):
        await self.console.command("RADIO " + self.url)
        await asyncio.sleep(0)
        self.assertEqual(self.played[-1].uri, self.url)
        self.assertEqual(self.config.read_text(), self.original)
        state = self.player.get_state().active
        self.assertEqual(state.track.title, "example.org")
        self.assertEqual(state.capabilities, {Action.PLAY, Action.PAUSE})
        self.assertEqual([item.id for item in state.queue], ["old"])
        self.assertFalse((await self.player.next()).accepted)
        await self.player.pause()
        self.assertEqual(self.manager.radio_status, Status.PAUSED)
        await self.player.play()
        await asyncio.sleep(0)
        self.assertEqual(self.played[-1].uri, self.url)
        await self.player.select_source("radio", "old")
        await asyncio.sleep(0)
        self.assertEqual(self.played[-1].title, "Old Radio")

    async def test_save_preserves_existing_yaml_and_does_not_restart(self):
        await self.console.command("radio " + self.url)
        await asyncio.sleep(0)
        task = self.manager.radio_task
        self.assertFalse((await self.player.save_radio("old")).accepted)
        self.assertEqual(self.config.read_text(), self.original)
        await self.console.command("radio save new My New Radio")
        self.assertIs(task, self.manager.radio_task)
        loaded = load_stations(self.config)
        self.assertEqual(loaded["new"].uri, self.url)
        self.assertEqual(loaded["new"].title, "My New Radio")
        self.assertEqual(loaded["old"].buffer_seconds, 10)
        self.assertTrue(self.config.read_text().startswith(self.original))
        self.assertEqual(self.player.get_state().active.track.title, "My New Radio")
        self.assertIn(Action.NEXT, self.player.get_state().active.capabilities)
        await self.player.next()
        self.assertEqual(self.manager.station, "old")

    async def test_invalid_and_stale_takeover(self):
        for url in ("file:///tmp/file", "https://", "https://example.org:abc/"):
            self.assertFalse((await self.player.select_source("radio", url)).accepted)
        self.assertEqual(self.manager.active, "qobuz")
        self.assertFalse((await self.player.save_radio("new")).accepted)
        await self.player.select_source("radio", self.url)
        await asyncio.sleep(0)
        valid = iter((True, False))
        self.assertFalse(await self.manager.remote_play(self.manager.epoch, self.session, lambda: next(valid)))
        await asyncio.sleep(0)
        self.assertEqual(self.played[-1].uri, self.url)
        self.assertTrue(await self.manager.remote_play(self.manager.epoch, self.session, lambda: True))
        self.assertIsNone(self.manager.radio_task)
