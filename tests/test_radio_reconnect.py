import asyncio
import unittest
from unittest.mock import AsyncMock

from audio.decoder import DecoderError
from audio.player import PlayableResource
from control_model import Action, Status
from sources import SourceManager


class RadioReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager = SourceManager(None, {"test": PlayableResource(
            "https://example.invalid/radio", title="Test", is_live=True)}, AsyncMock())
        self.addAsyncCleanup(self.manager.shutdown)

    async def test_failure_reconnects(self):
        recovered = asyncio.Event()

        async def play(resource, offset, started):
            started()
            if not recovered.is_set() and self.manager.radio_player.play.call_count == 1:
                raise DecoderError("test")
            recovered.set()
            await asyncio.Future()

        self.manager.radio_player.play = AsyncMock(side_effect=play)
        await self.manager.select_radio("test")
        await asyncio.sleep(0)
        self.assertEqual(self.manager.radio_status, Status.RECONNECTING)
        await asyncio.wait_for(recovered.wait(), 3)
        self.assertEqual(self.manager.radio_status, Status.PLAYING)

    async def test_pause_cancels_pending_retry(self):
        self.manager.radio_player.play = AsyncMock(side_effect=DecoderError("test"))
        await self.manager.select_radio("test")
        await asyncio.sleep(0)
        self.assertEqual(self.manager.radio_status, Status.RECONNECTING)
        await self.manager.radio_transport(Action.PAUSE)
        await asyncio.sleep(1.1)
        self.assertEqual(self.manager.radio_status, Status.PAUSED)
        self.manager.radio_player.play.assert_awaited_once()
