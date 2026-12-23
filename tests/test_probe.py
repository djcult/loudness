import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from qobuz_proxy.backends import BackendFactory, BackendRegistry
from qobuz_proxy.config import load_config
from qobuz_proxy.playback.player import QobuzPlayer
from qobuz_proxy.playback.queue import QobuzQueue
from qobuz_proxy.speaker import Speaker

from tests.test_support_probe import ProbeAdapter, UrlProbe, register


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_handoff(self):
        config = load_config(Path(__file__).with_name("test_support_probe.yaml"))
        speaker = Speaker(config.speakers[0], Mock(), "test")
        with patch.dict(BackendRegistry._backends):
            register()
            backend = await BackendFactory.create_from_config(speaker._build_component_config())
        self.assertIsInstance(backend, UrlProbe)

        url = "https://example.invalid/track.flac?signature=test"
        service = Mock()
        service.get_streaming_url = AsyncMock(return_value=url)
        service.get_metadata = AsyncMock()
        service.get_metadata.return_value.to_dict = Mock(
            return_value=dict(title="Test track", artist="Test artist", duration_ms=60000)
        )
        service.get_track_format.return_value = (27, 96000, 24)
        player = QobuzPlayer(QobuzQueue(), service, backend)
        await player.start()
        self.addAsyncCleanup(player.stop)
        self.assertTrue(backend.is_connected())
        for terminal in (True, False):
            output = io.StringIO()
            with patch.object(output, "isatty", return_value=terminal), redirect_stdout(output):
                self.assertTrue(await player.play_track(1, "123"))
            self.assertIn("Test artist — Test track (track 123)", output.getvalue())
            self.assertEqual(url in output.getvalue(), terminal)

    async def test_session_release_and_reselection(self):
        from qobuz_proxy import QobuzProxy
        from qobuz_proxy.connect import ConnectTokens, DiscoveryService, WsManager
        from qobuz_proxy.playback.command_handler import MSG_TYPE_SET_ACTIVE, MSG_TYPE_SET_STATE
        from qobuz_proxy.proto import payload

        config = load_config(Path(__file__).with_name("test_support_probe.yaml"))
        app = QobuzProxy(config)
        adapter = ProbeAdapter(app)
        speaker = Speaker(config.speakers[0], Mock(), "test")
        tokens = ConnectTokens(session_id="00000000-0000-4000-8000-000000000001")

        async def select():
            speaker._discovery.set_session(tokens)
            await speaker._setup_websocket(tokens)
            handler = speaker._playback_handler
            handler.note_connected()
            message = payload.QConnectMessage()
            message.srvrRndrSetActive.active = True
            await handler.dispatch_message(MSG_TYPE_SET_ACTIVE, message)

        async def play(track):
            message = payload.QConnectMessage()
            state = message.srvrRndrSetState
            state.currentQueueItem.trackId = state.currentQueueItem.queueItemId = track
            state.playingState = 2
            await speaker._playback_handler.dispatch_message(MSG_TYPE_SET_STATE, message)

        with (
            patch.dict(BackendRegistry._backends),
            patch.object(DiscoveryService, "start", AsyncMock()),
            patch.object(WsManager, "start", AsyncMock()),
            patch("qobuz_proxy.speaker.PlayReporter", return_value=Mock(
                note_playing=AsyncMock(), note_stopped=AsyncMock()
            )),
            redirect_stdout(io.StringIO()) as output,
            patch("tests.test_support_probe.display_url") as show,
        ):
            register()
            await adapter.command("status")
            self.assertIn("Check sign-in", output.getvalue())
            self.assertTrue(await speaker.start())
            self.addAsyncCleanup(speaker.stop)
            app._speakers.append(speaker)
            service = Mock()
            speaker._metadata_service = speaker._player.metadata = service
            service.get_streaming_url = AsyncMock(return_value="https://example.invalid/start")
            service.get_metadata = AsyncMock(return_value=None)
            service.get_track_format.return_value = (27, 96000, 24)
            service.refresh_streaming_url = AsyncMock(return_value="https://example.invalid/fresh")

            await select()
            await play(1)
            await adapter.command("status")
            self.assertIn("Loudness Probe: playing", output.getvalue())
            await adapter.command("refresh")
            service.refresh_streaming_url.assert_awaited_once_with("1")
            show.assert_called_with("https://example.invalid/fresh")

            await adapter.command("release")
            self.assertIsNone(speaker._discovery.get_received_tokens())
            self.assertEqual(speaker.get_status()["status"], "idle")
            await play(2)
            self.assertEqual(show.call_count, 2)
            await select()
            await play(3)
            self.assertEqual(show.call_count, 3)
            self.assertEqual(speaker._player.current_track.track_id, "3")
