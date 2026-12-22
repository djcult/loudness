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

from probe import UrlProbe, register


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_handoff(self):
        config = load_config(Path(__file__).with_name("probe.example.yaml"))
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
