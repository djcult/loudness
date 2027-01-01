"""Regression tests for per-station PyAV read timeouts."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from audio.pcm import PcmFormat
from audio.player import AudioPlayer, PlayableResource
from sources import load_stations, runtime_station


class RadioTimeoutTest(unittest.IsolatedAsyncioTestCase):
    def test_station_config_validation_and_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "radio.yaml"
            base = "stations:\n  test:\n    name: Test\n    url: https://example.invalid/radio\n"
            for field, expected in (("", 3), ("    read_timeout_seconds: 1\n", 1),
                                    ("    read_timeout_seconds: 30.5\n", 30.5),
                                    ("    read_timeout_seconds: 60\n", 60)):
                path.write_text(base + field)
                self.assertEqual(load_stations(path)["test"].read_timeout_seconds, expected)
            for bad in ("0", "-1", "61", "true", "null", "'30'", ".nan", ".inf"):
                path.write_text(base + f"    read_timeout_seconds: {bad}\n")
                with self.assertRaisesRegex(ValueError, "read_timeout_seconds"):
                    load_stations(path)
        self.assertEqual(runtime_station("https://example.invalid/live").read_timeout_seconds, 3)

    async def test_live_timeout_forwarded_in_both_paths(self):
        fmt = PcmFormat(44100, 2, 32)
        for buffer_seconds in (0, 0.1):
            for timeout in (3, 30):
                with self.subTest(buffer=buffer_seconds, timeout=timeout):
                    pcm = Mock()
                    pcm.write.return_value = 1
                    pcm.delay_frames.return_value = 0
                    resource = PlayableResource("https://example.invalid/live",
                                                seekable=False, is_live=True,
                                                buffer_seconds=buffer_seconds,
                                                read_timeout_seconds=timeout)
                    with patch("audio.pyav_decoder.decode",
                               return_value=(block for block in [(fmt, bytes(8))])) as decode:
                        await AudioPlayer(pcm).play(resource, 0, Mock())
                    decode.assert_called_once_with(resource.uri, 0, measure_bitrate=True,
                                                   read_timeout_seconds=timeout)
                    pcm.write.assert_called_once_with(bytes(8))

    async def test_non_live_decode_call_unchanged(self):
        fmt = PcmFormat(44100, 2, 32)
        pcm = Mock(write=Mock(return_value=1), delay_frames=Mock(return_value=0))
        resource = PlayableResource("unused")
        with patch("audio.pyav_decoder.decode",
                   return_value=(block for block in [(fmt, bytes(8))])) as decode:
            await AudioPlayer(pcm).play(resource, 0, Mock())
        decode.assert_called_once_with(resource.uri, 0)

    def test_pyav_open_preserves_open_timeout(self):
        from audio.pyav_decoder import decode
        with patch("audio.pyav_decoder.av.open") as av_open, patch(
                "audio.pyav_decoder._blocks", return_value=iter([])):
            av_open.return_value.__enter__.return_value.streams.audio = [Mock()]
            list(decode("https://example.invalid/live", 0))
            self.assertEqual(av_open.call_args.kwargs["timeout"], (8, 3))
            list(decode("https://example.invalid/live", 0, read_timeout_seconds=30))
            self.assertEqual(av_open.call_args.kwargs["timeout"], (8, 30))
