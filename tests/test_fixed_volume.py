"""Exercise the real speaker, player and Connect encoder without opening a DAC."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from qobuz_proxy import QobuzProxy, speaker as upstream
from qobuz_proxy.backends import BackendFactory

from qobuz import QobuzSource, loudness_factory, playback_config


class FixedVolumeTest(unittest.IsolatedAsyncioTestCase):
    def test_existing_alsa_config(self):
        original = """speakers:
  - name: My streamer
    uuid: 00000000-0000-4000-8000-000000000002
    backend: stub
    http_port: 18690
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alsa.yaml"
            path.write_text(original)
            sc = playback_config(path).speakers[0]
            self.assertEqual(sc.uuid, "00000000-0000-4000-8000-000000000002")
            self.assertEqual(sc.name, "My streamer")
            self.assertEqual(sc.audio_device, "hw:Interface,0")
            self.assertTrue(sc.fixed_volume)
            self.assertEqual(path.read_text(), original)

    async def test_output_config_and_override(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alsa.yaml"
            for value, expected in [("loudness", "hw:Interface,0"), ("hw:USB,1", "hw:USB,1")]:
                path.write_text(f"speakers:\n  - backend: local\n    audio_device: {value}\n")
                config = playback_config(path)
                app = QobuzProxy(config)
                component = upstream.Speaker(config.speakers[0], Mock(), "test")._build_component_config()
                for override in (None, "hw:TEST,0"):
                    with loudness_factory(app, override) as factory:
                        backend = await factory.create_from_config(component)
                        self.assertEqual(backend.player.pcm.device, override or expected)
            path.write_text("speakers:\n  - backend: local\n    audio_device: plughw:USB,0\n")
            with self.assertRaises(SystemExit):
                playback_config(path)

    async def test_fixed_on_selection_reconnect_and_reselection(self):
        config = playback_config(Path(__file__).resolve().parents[1] / "config.example/alsa.yaml")
        app = QobuzProxy(config)
        speaker = upstream.Speaker(config.speakers[0], Mock(), "test")
        tokens = upstream.ConnectTokens(session_id="00000000-0000-4000-8000-000000000001")

        async def check_join():
            manager = speaker._ws_manager
            manager._ws = AsyncMock()
            await manager._send_join_session()
            frame = manager._codec.decode_frame(manager._ws.send.call_args.args[0])
            batch = manager._codec.decode_qconnect_batch(frame.payload)
            info = batch.messages[0].rndrSrvrJoinSession.deviceInfo
            self.assertEqual(info.capabilities.volumeRemoteControl, 1)  # DEVICE

        with (
            loudness_factory(app, "hw:TEST,0"),
            patch.object(upstream.DiscoveryService, "start", AsyncMock()),
            patch.object(upstream.WsManager, "start", AsyncMock()),
        ):
            self.assertTrue(await speaker.start())
            try:
                app._speakers.append(speaker)
                self.assertIsInstance(speaker._backend, QobuzSource)
                await speaker._setup_websocket(tokens)
                await check_join()
                with patch.object(speaker._backend, "set_volume", AsyncMock()) as write:
                    self.assertEqual(await speaker._player.set_volume(5), 100)
                    self.assertEqual(await speaker._player.set_volume_delta(-3), 100)
                    self.assertEqual(await speaker._player.get_volume(), 100)
                    write.assert_not_awaited()
                await check_join()
                await speaker._on_external_playback()
                await speaker._setup_websocket(tokens)
                await check_join()
            finally:
                await speaker.stop()
        self.assertIs(upstream.BackendFactory, BackendFactory)

    async def test_other_devices_delegate_and_unsafe_config_fails(self):
        config = playback_config(Path(__file__).resolve().parents[1] / "config.example/alsa.yaml")
        app = QobuzProxy(config)
        component = upstream.Speaker(config.speakers[0], Mock(), "test")._build_component_config()
        with loudness_factory(app, "hw:TEST,0") as factory:
            component.backend.local.fixed_volume = False
            with self.assertRaisesRegex(RuntimeError, "fixed volume"):
                await factory.create_from_config(component)
            component.backend.local.device = "default"
            with patch.object(BackendFactory, "create_from_config", AsyncMock()) as original:
                await factory.create_from_config(component)
                original.assert_awaited_once_with(component)
