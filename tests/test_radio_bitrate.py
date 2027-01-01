import unittest

from audio.bitrate import PacketBitrate
from audio.pcm import PcmFormat


class PacketBitrateTests(unittest.TestCase):
    def test_constant_and_variable_rate(self):
        meter = PacketBitrate()
        meter.add(16000, .5)
        self.assertIsNone(meter.bitrate)
        meter.add(16000, .5)
        self.assertEqual(meter.bitrate, 256000)
        for _ in range(8):
            meter.add(16000, .5)
        for _ in range(5):
            meter.add(48000, .5)
        self.assertEqual(meter.bitrate, 512000)
        for _ in range(5):
            meter.add(48000, .5)
        self.assertEqual(meter.bitrate, 768000)

    def test_missing_duration_and_flush(self):
        meter = PacketBitrate()
        meter.add(16000, 0)
        meter.add(16000, 1)
        self.assertEqual(meter.bitrate, 256000)
        meter.add(0, 1)
        self.assertEqual(meter.bitrate, 256000)

    def test_measurement_does_not_change_output_format(self):
        self.assertEqual(PcmFormat(44100, 2, 32, measured_bitrate=256000),
                         PcmFormat(44100, 2, 32, measured_bitrate=847000))


class RadioPlayerBitrateTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_and_buffered_use_consumed_block_metadata(self):
        import sys
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from audio.player import AudioPlayer, PlayableResource

        for seconds in (0, 1):
            with self.subTest(buffer_seconds=seconds):
                pcm = Mock()
                pcm.delay_frames.return_value = 0
                player = AudioPlayer(pcm)
                first = PcmFormat(4, 1, 16, measured_bitrate=256000)
                second = PcmFormat(4, 1, 16, measured_bitrate=847000)
                blocks = [(first, b"\x01\x00" * 4), (second, b"\x02\x00" * 4)]
                decode = Mock(return_value=(block for block in blocks))
                observed = []

                def write(data):
                    observed.append((player.audio_format.measured_bitrate, data))
                    return len(data) // 2

                pcm.write.side_effect = write
                with patch.dict(sys.modules, {"audio.pyav_decoder": SimpleNamespace(decode=decode)}):
                    await player.play(PlayableResource("unused", is_live=True,
                                                       buffer_seconds=seconds), 0, Mock())
                decode.assert_called_once_with("unused", 0, measure_bitrate=True,
                                               read_timeout_seconds=3)
                pcm.open.assert_called_once_with(first)
                self.assertEqual(observed, [(256000, blocks[0][1]), (256000, blocks[1][1])])
                self.assertEqual(player.audio_format.measured_bitrate, 847000)


class PyAVBitrateTests(unittest.TestCase):
    def test_synthetic_flac_is_bit_identical_with_measurement(self):
        import importlib.util
        from pathlib import Path
        import shutil
        import subprocess
        import tempfile
        import wave

        if importlib.util.find_spec("av") is None or not shutil.which("flac"):
            self.skipTest("Requires PyAV and the FLAC encoder")
        from audio.pyav_decoder import decode

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp, "test.wav")
            flac_path = Path(tmp, "test.flac")
            # Synthetic PCM only; no live radio or network dependency.
            raw = bytes(range(256)) * 2205
            with wave.open(str(wav_path), "wb") as wav:
                wav.setparams((2, 2, 44100, 0, "NONE", ""))
                wav.writeframes(raw)
            subprocess.run(["flac", "-s", "-f", "-o", str(flac_path), str(wav_path)],
                           check=True, capture_output=True)
            plain = list(decode(str(flac_path), 0))
            measured = list(decode(str(flac_path), 0, measure_bitrate=True))
            self.assertEqual(b"".join(data for _, data in plain), raw)
            self.assertEqual(b"".join(data for _, data in measured), raw)
            self.assertTrue(all(fmt.measured_bitrate is None for fmt, _ in plain))
            rate = measured[-1][0].measured_bitrate
            self.assertGreater(rate, 0)
            self.assertLess(rate, 44100 * 2 * 16)
