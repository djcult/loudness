import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from audio.player import PlayableResource
from qobuz import source_command_handler
from qobuz_proxy.proto import payload
from sources import SourceManager
from control_model import CommandResult, Status


def state(playing=None, track=None):
    msg = payload.QConnectMessage(messageType=41)
    data = msg.srvrRndrSetState
    data.SetInParent()
    if playing is not None:
        data.playingState = playing
    if track is not None:
        data.currentQueueItem.trackId = track
        data.currentQueueItem.queueItemId = 10
    return msg


class TakeoverTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager = SourceManager(Mock(), {"a": PlayableResource("url")},
                                     AsyncMock(), lambda: (self.handler, self.handler._generation))
        async def radio(*args):
            await asyncio.Future()
        self.manager.radio_player = Mock(play=radio)
        self.handler = source_command_handler(self.manager)(Mock())
        self.handler._active = True
        self.handler.handle_message = AsyncMock()
        self.addAsyncCleanup(self.manager.shutdown)

    async def test_fresh_play_on_current_connection(self):
        await self.manager.select_radio("a")
        await self.handler.dispatch_message(41, state(1))
        await self.handler.dispatch_message(41, state(3))
        self.assertEqual(self.manager.active, "radio")
        await self.handler.dispatch_message(41, state(2, 0xffffffff))
        self.assertEqual(self.manager.active, "radio")
        msg = state(2, 123)
        await self.handler.dispatch_message(41, msg)
        self.assertEqual(self.manager.active, "qobuz")
        self.assertIsNone(self.manager.radio_task)
        self.handler.handle_message.assert_awaited_with(41, msg, self.handler._generation)

    async def test_capture_takeover_releases_alsaloop_before_dispatch(self):
        fm1 = Mock(status=Status.STOPPED, process=None)
        async def start():
            fm1.status = Status.PLAYING
            fm1.process = object()
            return CommandResult(True)
        async def stop():
            fm1.status = Status.STOPPED
            fm1.process = None
        fm1.start = AsyncMock(side_effect=start)
        fm1.stop = AsyncMock(side_effect=stop)
        self.manager.capture_devices["fm1"] = fm1
        await self.manager.select_capture("fm1")
        await self.handler.dispatch_message(41, state(3))
        self.assertEqual(self.manager.active, "capture")
        self.assertIsNotNone(fm1.process)
        await self.handler.dispatch_message(41, state(2, 0xffffffff))
        self.assertEqual(self.manager.active, "capture")

        async def handle(*args):
            self.assertIsNone(fm1.process)
            self.assertEqual(self.manager.active, "qobuz")
        self.handler.handle_message = AsyncMock(side_effect=handle)
        msg = state(2, 123)
        await self.handler.dispatch_message(41, msg)
        fm1.stop.assert_awaited_once()
        self.handler.handle_message.assert_awaited_once_with(41, msg, self.handler._generation)

    async def test_bare_play_requires_loaded_track(self):
        await self.manager.select_radio("a")
        self.handler.player.current_track = None
        await self.handler.dispatch_message(41, state(2))
        self.assertEqual(self.manager.active, "radio")
        self.handler.player.current_track = Mock()
        await self.handler.dispatch_message(41, state(2))
        self.assertEqual(self.manager.active, "qobuz")

    async def test_old_play_queued_before_radio_selection(self):
        task = self.handler.dispatch_message(41, state(2, 123))
        await self.manager.select_radio("a")
        await task
        self.assertEqual(self.manager.active, "radio")
        self.handler.handle_message.assert_not_awaited()

    async def test_reconnect_requires_new_active_play(self):
        await self.manager.select_radio("a")
        stale = self.handler.dispatch_message(41, state(2, 123))
        self.handler.note_disconnected()
        await stale
        await self.handler.dispatch_message(41, state(2, 123))
        self.assertEqual(self.manager.active, "radio")
        self.handler.handle_message.assert_not_awaited()
        self.handler._note_active(True)
        # Reactivation and paused snapshots do not replace radio.
        await self.handler.dispatch_message(41, state(3, 123))
        self.assertEqual(self.manager.active, "radio")
        msg = state(2, 123)
        await self.handler.dispatch_message(41, msg)
        self.assertEqual(self.manager.active, "qobuz")
        self.handler.handle_message.assert_awaited_with(41, msg, self.handler._generation)

    async def test_reconnect_diagnostics_distinguish_renderer_activation_and_play(self):
        await self.manager.select_radio("a")
        with self.assertLogs("loudness", level="DEBUG") as captured:
            self.handler.note_disconnected()
            activate = payload.QConnectMessage(messageType=43)
            activate.srvrRndrSetActive.active = True
            await self.handler.dispatch_message(43, activate)
            await self.handler.dispatch_message(41, state(3, 123))
            self.assertEqual(self.manager.active, "radio")
            self.handler.player.current_track = None
            await self.handler.dispatch_message(41, state(2))
            self.assertEqual(self.manager.active, "radio")
        log = "\n".join(captured.output)
        self.assertIn("ownership reset", log)
        self.assertIn("SET_ACTIVE: active=True", log)
        self.assertIn("SET_STATE: intent=PAUSED item=present", log)
        self.assertIn("SET_STATE: intent=PLAYING item=absent loaded=False", log)
        self.assertIn("no current track", log)

    async def test_radio_started_without_active_renderer(self):
        self.handler.note_disconnected()
        await self.manager.select_radio("a")
        self.handler._note_active(True)
        await self.handler.dispatch_message(41, state(2, 123))
        self.assertEqual(self.manager.active, "qobuz")

    async def test_reselected_renderer_can_take_over(self):
        await self.manager.select_radio("a")
        self.handler._note_active(False)
        await self.handler.dispatch_message(41, state(2, 123))
        self.assertEqual(self.manager.active, "radio")
        self.handler._note_active(True)
        await self.handler.dispatch_message(41, state(2, 123))
        self.assertEqual(self.manager.active, "qobuz")

    async def test_replaced_handler_cannot_take_over(self):
        await self.manager.select_radio("a")
        old = self.handler
        self.handler = source_command_handler(self.manager)(Mock())
        self.handler._note_active(True)
        self.handler.handle_message = AsyncMock()
        await old.dispatch_message(41, state(2, 123))
        self.assertEqual(self.manager.active, "radio")
        old.handle_message.assert_not_awaited()
        await self.handler.dispatch_message(41, state(2, 123))
        self.assertEqual(self.manager.active, "qobuz")

    async def test_pause_during_slow_radio_release(self):
        # Simulate native ALSA/decoder cancellation waiting for a blocking read.
        draining = asyncio.Event()
        release = asyncio.Event()
        entered = asyncio.Event()

        async def play(*args):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                draining.set()
                await release.wait()

        self.manager.radio_player = Mock(play=play)
        await self.manager.select_radio("a")
        await asyncio.wait_for(entered.wait(), 1)
        enter = self.handler.dispatch_message(41, state(2, 123))
        await asyncio.wait_for(draining.wait(), 1)
        pause = self.handler.dispatch_message(41, state(3))
        release.set()
        await asyncio.gather(enter, pause)
        self.assertEqual(self.manager.active, "radio")
        self.assertIsNotNone(self.manager.radio_task)
        self.handler.handle_message.assert_awaited_once_with(41, state(3), self.handler._generation)

    async def test_play_during_initial_stop_does_not_steal_radio(self):
        stopping = asyncio.Event()
        release = asyncio.Event()

        async def stop():
            stopping.set()
            await release.wait()

        self.manager.stop_qobuz = stop
        choose = asyncio.create_task(self.manager.select_radio("a"))
        await asyncio.wait_for(stopping.wait(), 1)
        await self.handler.dispatch_message(41, state(2, 123))
        release.set()
        await choose
        self.assertEqual(self.manager.active, "radio")
        self.handler.handle_message.assert_not_awaited()
