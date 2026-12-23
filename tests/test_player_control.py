import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from audio.pcm import PcmFormat
from audio.player import PlayableResource
from console import Console
from control_model import Action, CommandResult, Status, Track
from player_control import PlayerController, QobuzMediaSource
from qobuz import QobuzSource
from qobuz_proxy.backends import BackendTrackMetadata
from sources import SourceManager


class PlayerControlTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = object()
        self.started = asyncio.Event()
        self.fmt = PcmFormat(44100, 2, 16)

        async def stream(resource, offset, started):
            started()
            self.started.set()
            await asyncio.Future()

        audio = Mock(play=stream, position_ms=1200, decoder="pyav", audio_format=self.fmt)
        self.backend = QobuzSource("test", audio, None)
        self.manager = SourceManager(Mock(), {
            "a": PlayableResource("https://example.invalid/private-radio", title="A",
                                  artwork_url="https://example.invalid/logo.png"),
            "b": PlayableResource("https://example.invalid/b", title="B"),
        }, self.backend.stop, lambda: self.session)
        self.backend.allowed = self.manager.qobuz_allowed
        self.manager.radio_player = Mock(play=stream, audio_format=PcmFormat(48000, 2, 32))
        self.mirror = SimpleNamespace(version=object(), active=7, current=22, transport_available=True,
                                      rows=[(22, 100), (11, 100), (33, 300)],
                                      tracks={100: Track("100", "Song", "Artist")})
        self.service = Mock(transport=AsyncMock(return_value=CommandResult(True)),
                            command=AsyncMock(), get_controller=lambda: self.mirror)
        qobuz = QobuzMediaSource(self.manager, self.service, lambda: self.backend)
        self.player = PlayerController(self.manager, qobuz)
        self.addAsyncCleanup(self.backend.stop)
        self.addAsyncCleanup(self.manager.shutdown)

    async def test_state_separates_local_playback_and_account_queue(self):
        await self.backend.play("signed-secret", BackendTrackMetadata(
            "100", title="Song", artist="Artist", album="Album", duration_ms=5000,
            artwork_url="https://example.invalid/art"))
        state = self.player.get_state().active
        self.assertEqual(state.status, Status.PLAYING)
        self.assertEqual(state.track, Track("100", "Song", "Artist", "Album",
                                           "https://example.invalid/art", 5000))
        self.assertEqual(state.audio_format, self.fmt)
        self.assertEqual(state.position_ms, 1200)
        self.assertEqual([item.id for item in state.queue], ["22", "11", "33"])
        self.assertEqual(state.current_item_id, "22")
        self.assertNotIn("signed-secret", repr(state))
        self.assertIn(Action.SEEK, state.capabilities)
        self.assertTrue((await self.player.seek(2500)).accepted)
        self.service.transport.assert_awaited_once_with(Action.SEEK, 2500)
        self.mirror.version = None
        self.assertFalse(self.player.get_state().active.queue_known)
        self.assertEqual(self.player.get_state().active.queue, ())
        self.session = None
        self.assertFalse(self.player.get_state().active.transport_available)
        self.assertFalse((await self.player.next()).accepted)
        self.service.transport.assert_awaited_once()
        self.mirror = None
        self.assertEqual(self.player.get_state().active.track.title, "Song")

    async def test_radio_snapshot_and_console_routing(self):
        terminal = Console(self.player)
        await terminal.command("radio a")
        await asyncio.wait_for(self.started.wait(), 1)
        state = self.player.get_state().active
        self.assertEqual(state.status, Status.PLAYING)
        self.assertEqual(state.track.title, "A")
        self.assertEqual(state.track.artwork_url, "https://example.invalid/logo.png")
        self.assertEqual(state.queue[0].track, state.track)
        self.assertIsNone(state.position_ms)
        self.assertEqual(state.audio_format.sample_rate, 48000)
        self.assertNotIn("private-radio", repr(state))
        self.assertNotIn(Action.SEEK, state.capabilities)
        self.assertFalse((await self.player.seek(100)).accepted)
        await terminal.command("next")
        self.assertEqual(self.player.get_state().active.current_item_id, "b")
        self.assertEqual(self.player.get_state().active.track.artwork_url, "")
        await terminal.command("pause")
        self.assertEqual(self.player.get_state().active.status, Status.PAUSED)
        self.assertIsNone(self.player.get_state().active.audio_format)
        await terminal.command("titles")
        self.service.command.assert_awaited_once_with("titles")
        await terminal.command("session-check")
        self.service.command.assert_awaited_with("session-check")
        self.service.transport.assert_not_awaited()
        # Inspection of the account queue remains available on radio.
        self.assertEqual(len(self.player.source_state("qobuz").queue), 3)

    async def test_subscriptions_observe_remote_takeover_and_coalesce(self):
        worker = asyncio.create_task(self.player.observe(.005))
        try:
            async with self.player.subscribe() as events:
                self.assertEqual((await events.get()).active.source, "qobuz")
                await self.player.select_source("radio", "a")
                await asyncio.wait_for(self.started.wait(), 1)
                await self.player.next()
                await self.player.pause()
                event = events.get_nowait()
                self.assertEqual(event.active.current_item_id, "b")
                self.assertEqual(event.active.status, Status.PAUSED)
                self.assertTrue(events.empty())
                # A Connect app command can take ownership without going
                # through the local console or PlayerController.
                await self.manager.remote_play(self.manager.epoch, self.session, lambda: True)
                event = await asyncio.wait_for(events.get(), 1)
                self.assertEqual(event.active.source, "qobuz")
                self.mirror.rows.reverse()
                event = await asyncio.wait_for(events.get(), 1)
                self.assertEqual(event.active.queue[0].id, "33")
                # Previous event objects remain immutable snapshots.
                self.mirror.rows.reverse()
                self.assertEqual(event.active.queue[0].id, "33")
            self.assertFalse(self.player._subscribers)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
