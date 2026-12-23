import asyncio
import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from qobuz_proxy.backends import BackendTrackMetadata, BufferStatus, PlaybackState
from qobuz_proxy.playback.player import QobuzPlayer
from qobuz_proxy.playback.queue import QobuzQueue

from tests.test_support_probe import ProbeAdapter, UrlProbe

URL = "https://example.invalid/private/track?signature=secret"


def track(number, duration=60000):
    return BackendTrackMetadata(track_id=str(number), duration_ms=duration,
                                sample_rate=96000, bit_depth=24)


class TransportTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.output = io.StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.now = 100.0
        self.backend = UrlProbe(clock=lambda: self.now)
        self.addAsyncCleanup(self.backend.disconnect)
        self.service = Mock(max_quality=27)
        self.service.get_track_format.return_value = (7, 96000, 24)
        self.service.get_metadata = AsyncMock(return_value=None)
        self.service.get_streaming_url = AsyncMock(return_value=URL)
        self.player = QobuzPlayer(QobuzQueue(), self.service, self.backend)
        speaker = SimpleNamespace(_backend=self.backend, _player=self.player,
                                  _metadata_service=self.service, name="Probe",
                                  get_status=lambda: {"status": self.player.state.name})
        self.command = ProbeAdapter(SimpleNamespace(_speakers=[speaker])).command
        await self.backend.play(URL, track(1))

    async def test_clock_pause_seek_buffer_resume(self):
        b = self.backend
        self.now += 2
        await b.pause()
        self.now += 10
        self.assertEqual(await b.get_position(), 2000)
        await b.seek(3000)
        self.now += 1
        self.assertEqual(b.position_ms, 3000)
        await b.resume()
        self.now += 2
        await self.command("buffer")
        self.assertEqual(await b.get_buffer_status(), BufferStatus.LOW)
        self.now += 20
        self.assertEqual(b.position_ms, 5000)
        await self.command("buffer")
        self.assertEqual(await b.get_buffer_status(), BufferStatus.OK)
        self.now += 1
        self.assertEqual(b.position_ms, 6000)
        await self.command("nearend")
        self.assertEqual(b.position_ms, 55000)

    async def test_real_timer_and_single_completion(self):
        b = UrlProbe()
        self.addAsyncCleanup(b.disconnect)
        ended = asyncio.Event()
        callback = Mock(side_effect=ended.set)
        b.on_track_ended(callback)
        await b.play(URL, track(1, 20))
        await asyncio.wait_for(ended.wait(), 1)
        b.finish()
        callback.assert_called_once()
        self.assertEqual(await b.get_state(), PlaybackState.STOPPED)

    async def test_stale_timer_cannot_finish_replacement(self):
        b = self.backend
        callback = Mock()
        b.on_track_ended(callback)
        await b.seek(60000)
        await b.set_next_track(URL, track(2), 22)
        await b.play(URL, track(3, 0))
        await asyncio.sleep(0.01)
        self.assertIsNone(b.pending)
        self.assertEqual(b.current.metadata.track_id, "3")
        self.assertIsNone(b._timer)
        callback.assert_not_called()
        await self.command("nearend")
        self.assertIn("Unknown duration", self.output.getvalue())

    async def test_upstream_queue_edit_transition_and_end(self):
        player = self.player
        upcoming = {"trackId": "2", "queueItemId": 20}
        player.set_next_track_callbacks(lambda: upcoming or None, upcoming.clear)
        self.assertTrue(await player.play_track(10, "1"))
        await player.on_next_track_info_changed()
        self.assertEqual(self.backend.pending.queue_id, 20)
        upcoming.update(trackId="3", queueItemId=30)
        await player.on_next_track_info_changed()
        await self.command("next")
        self.assertIn("Queue 30", self.output.getvalue())
        await self.command("end")
        await asyncio.sleep(0)
        self.assertEqual(player.current_track.track_id, "3")
        self.assertEqual(self.backend.current.metadata.track_id, "3")
        self.assertIsNone(self.backend.pending)
        self.assertFalse(upcoming)
        self.assertEqual(self.backend.position_ms, 0)
        await self.command("end")
        await asyncio.sleep(0)
        self.assertEqual(player.state, PlaybackState.STOPPED)

    async def test_clear_error_and_recovery(self):
        b = self.backend
        await b.set_next_track(URL, track(2), 20)
        await b.clear_next_track()
        self.assertIsNone(b.pending)
        await b.set_next_track(URL, track(3), 30)
        with self.assertLogs(level="ERROR"):
            await self.command("error")
        self.assertEqual(self.player.state, PlaybackState.ERROR)
        self.assertIsNone(b.pending)
        self.assertIsNone(b._timer)
        self.assertTrue(await self.player.play_track(40, "4"))
        self.assertEqual(await b.get_state(), PlaybackState.PLAYING)

    async def test_diagnostics_hide_signed_urls(self):
        with self.assertLogs("loudness", level="INFO") as messages:
            await self.backend.set_next_track(URL, track(2), 20)
        await self.command("status")
        await self.command("next")
        text = self.output.getvalue() + str(messages.output)
        for expected in ("96000Hz", "24bit", "quality=27 resolved=7", "host=example.invalid",
                         "url_id=", "set_next_track"):
            self.assertIn(expected, text)
        self.assertNotIn("secret", text)
        self.assertNotIn("private", text)
