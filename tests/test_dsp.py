import asyncio
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from audio.dsp import Band, DspOutput, DspSettings, Profile, load_dsp
from audio.pcm import AlsaError, PcmFormat
from sources import SourceManager
from console import Console
from player_control import PlayerController, QobuzMediaSource


class DspTest(unittest.TestCase):
    def setUp(self):
        self.settings = load_dsp(Path(__file__).resolve().parents[1] / "config.example/dsp.yaml")
        self.fmt = PcmFormat(48000, 2, 32)

    def test_bypass_does_not_load_eq_or_copy_bytes(self):
        pcm = Mock()
        output = DspOutput(pcm, self.settings)
        data = bytes(range(32))
        with patch.dict(sys.modules, {"audio.eq": None}):
            output.open(self.fmt)
            output.write(data)
            self.assertIs(pcm.write.call_args.args[0], data)
            output.close()

    def test_bypass_lossless_padding_without_numeric_libraries(self):
        for bits in (16, 24):
            for channels in (1, 2):
                with self.subTest(bits=bits, channels=channels):
                    pcm = Mock()
                    output = DspOutput(pcm, self.settings)
                    fmt = PcmFormat(44100, channels, bits, total_samples=3)
                    values = [-(1 << (bits - 1)), -1, 0, 1, (1 << (bits - 1)) - 1, 42]
                    raw = b"".join(n.to_bytes(bits // 8, "little", signed=True) for n in values)
                    expected = b"".join((n << (32 - bits)).to_bytes(4, "little", signed=True)
                                        for n in values)
                    with patch.dict(sys.modules, {"audio.eq": None}):
                        output.open(fmt)
                        pcm.open.assert_called_once_with(PcmFormat(44100, channels, 32, 3))
                        output.write(raw)
                        self.assertEqual(pcm.write.call_args.args[0], expected)
                        with self.assertRaises(AlsaError):
                            output.write(raw[:-1])
                        output.close()

    def test_low_bit_depth_dsp_keeps_fractional_precision_in_s32(self):
        self.settings.profiles["test"] = Profile(-6, ())
        self.settings.selected = "test"
        for bits in (16, 24):
            with self.subTest(bits=bits):
                self.settings.enabled = True
                pcm = Mock()
                output = DspOutput(pcm, self.settings)
                output.open(PcmFormat(44100, 2, bits))
                # A single least-significant input bit, attenuated by -6 dB,
                # must not be rounded back to that input bit depth.
                raw = (1).to_bytes(bits // 8, "little", signed=True)
                raw += (-1).to_bytes(bits // 8, "little", signed=True)
                promoted = 1 << (32 - bits)
                expected = round(promoted * 10 ** (-6 / 20))
                output.write(raw)
                actual = pcm.write.call_args.args[0]
                self.assertEqual(int.from_bytes(actual[:4], "little", signed=True), expected)
                self.assertEqual(int.from_bytes(actual[4:], "little", signed=True), -expected)
                self.assertNotEqual(expected % promoted, 0)

    def test_live_toggle_low_bit_depth_keeps_one_s32_handle(self):
        self.settings.profiles["test"] = Profile(-6, ())
        self.settings.selected = "test"
        for bits in (16, 24):
            with self.subTest(bits=bits):
                self.settings.enabled = False
                pcm = Mock(write=Mock(return_value=1920))
                output = DspOutput(pcm, self.settings)
                output.open(PcmFormat(48000, 2, bits))
                sample = 17
                raw = sample.to_bytes(bits // 8, "little", signed=True) * 3840
                padded_sample = sample << (32 - bits)
                padded = padded_sample.to_bytes(4, "little", signed=True) * 3840
                self.assertEqual(output.write(raw), 1920)
                self.assertEqual(pcm.write.call_args.args[0], padded)
                self.settings.enabled = True
                self.assertEqual(output.write(raw), 1920)
                wet = pcm.write.call_args.args[0]
                self.assertEqual(len(wet), len(padded))
                self.assertEqual(int.from_bytes(wet[-4:], "little", signed=True),
                                 round(padded_sample * 10 ** (-6 / 20)))
                self.settings.enabled = False
                self.assertEqual(output.write(raw), 1920)
                self.assertEqual(pcm.write.call_args.args[0][960*8:], padded[960*8:])
                self.assertIsNone(output.stream)
                output.write(raw)
                self.assertEqual(pcm.write.call_args.args[0], padded)
                pcm.open.assert_called_once_with(PcmFormat(48000, 2, 32))
                pcm.close.assert_not_called()

    def test_loudness_profile(self):
        profile = self.settings.profiles["loudness"]
        self.assertEqual(profile.preamp_db, -6)
        self.assertEqual([(b.type, b.frequency_hz, b.gain_db, b.slope) for b in profile.filters],
                         [("low_shelf", 160, 6, .5), ("high_shelf", 3500, 1, .5)])

    def test_frequency_response(self):
        import numpy as np
        from scipy.signal import sosfreqz
        from audio.eq import coefficients
        for rate in (44100, 48000, 96000, 192000):
            for band, expected in [(Band("low_shelf", 160, 6), [6, 3, 0]),
                                   (Band("high_shelf", 3500, 1), [0, .5, 1]),
                                   (Band("peak", 1000, -6, q=2), [0, -6, 0])]:
                _, response = sosfreqz([coefficients(band, rate)], worN=[1, band.frequency_hz, rate/2-1], fs=rate)
                np.testing.assert_allclose(20*np.log10(abs(response)), expected, atol=.01)

    def test_filter_history_and_channels(self):
        import numpy as np
        from audio.eq import EqStream, encode, decode
        rng = np.random.default_rng(42)
        data = np.zeros((10000, 2))
        data[:, 0] = rng.integers(-1000000, 1000000, len(data))
        for bits in (16, 24, 32):
            fmt = PcmFormat(48000, 2, bits)
            raw = encode(data / (64 if bits == 16 else 1), bits)
            whole = EqStream(fmt, self.settings.profiles, "loudness").process(raw, "loudness")
            split = EqStream(fmt, self.settings.profiles, "loudness")
            stride = 2 * bits // 8
            parts = [split.process(raw[i:i+437*stride], "loudness") for i in range(0,len(raw),437*stride)]
            self.assertEqual(whole, b"".join(parts))
            self.assertTrue(np.all(decode(whole, fmt)[:, 1] == 0))
            self.assertNotEqual(whole, raw)

    def test_live_toggle_crossfade_and_exact_tail(self):
        import numpy as np
        from audio.eq import encode, decode
        self.settings.profiles["test"] = Profile(-6, ())
        self.settings.selected = "test"
        pcm = Mock()
        output = DspOutput(pcm, self.settings)
        output.open(self.fmt)
        raw = encode(np.full((1920, 2), 1000000), 32)
        self.settings.enabled = True
        output.write(raw)
        wet = decode(pcm.write.call_args.args[0], self.fmt)
        self.assertGreater(wet[0,0], 990000)
        self.assertAlmostEqual(wet[-1,0], 501187, delta=1)
        self.settings.enabled = False
        output.write(raw)
        turned_off = pcm.write.call_args.args[0]
        self.assertEqual(turned_off[960*8:], raw[960*8:])
        self.assertGreater(decode(turned_off, self.fmt)[0,0], 501187)
        self.assertIsNone(output.stream)
        output.write(raw)
        self.assertIs(pcm.write.call_args.args[0], raw)

    def test_live_profile_change(self):
        import numpy as np
        from audio.eq import EqStream, encode, decode
        profiles = {"a": Profile(-6, ()), "b": Profile(-12, ())}
        stream = EqStream(self.fmt, profiles, "a")
        raw = encode(np.full((1920, 2), 1000000), 32)
        before = decode(stream.process(raw, "a"), self.fmt)
        self.assertAlmostEqual(before[-1, 0], 501187, delta=1)
        halfway = decode(stream.process(raw[:480*8], "b"), self.fmt)
        after = decode(stream.process(raw[480*8:], "b"), self.fmt)
        self.assertAlmostEqual(halfway[-1, 0], (501187+251189)/2, delta=2)
        self.assertAlmostEqual(after[-1, 0], 251189, delta=1)
        self.assertEqual(set(stream.filters), {"b"})

    def test_enabled_at_open_and_clipping(self):
        import numpy as np
        from audio.eq import encode, decode
        self.settings.enabled = True
        self.settings.selected = "test"
        self.settings.profiles["test"] = Profile(-6, ())
        pcm = Mock()
        output = DspOutput(pcm, self.settings)
        output.open(self.fmt)
        output.write(encode(np.full((100,2), 1000000), 32))
        self.assertEqual(decode(pcm.write.call_args.args[0], self.fmt)[0,0], 501187)
        for bits in (16,24,32):
            fmt = PcmFormat(48000, 2, bits)
            raw = encode(np.array([[1e20, -1e20]]), bits)
            self.assertEqual(list(decode(raw, fmt)[0]), [2**(bits-1)-1, -2**(bits-1)])

    def test_clipping_monitor_reports_only_actual_saturation_and_throttles(self):
        import numpy as np
        from audio.eq import ClippingMonitor, encode
        limit = 2**31
        monitor = ClippingMonitor(self.fmt, "test")
        with patch("audio.eq.time.monotonic", return_value=0), patch(
                "audio.eq.logging.getLogger") as logger:
            encode(np.array([[limit-1., -float(limit)]]), 32, monitor)
            logger.assert_not_called()
            clipped = np.array([[2.*limit, -2.*limit]])
            raw = encode(clipped, 32, monitor)
            self.assertEqual(int.from_bytes(raw[:4], "little", signed=True), limit-1)
            self.assertEqual(int.from_bytes(raw[4:], "little", signed=True), -limit)
            self.assertEqual(logger.return_value.warning.call_count, 1)
            args = logger.return_value.warning.call_args.args
            self.assertEqual(args[1:4], ("test", 48000, 2))
            self.assertAlmostEqual(args[4], 6.0206, places=3)
            encode(clipped, 32, monitor)
            self.assertEqual(logger.return_value.warning.call_count, 1)
            monitor.flush()
            self.assertEqual(logger.return_value.warning.call_count, 2)

    def test_boosted_dsp_clipping_logged_on_shared_output(self):
        import numpy as np
        from audio.eq import encode
        self.settings.profiles["boost"] = Profile(0, (Band("peak", 1000, 12),))
        self.settings.selected = "boost"
        self.settings.enabled = True
        output = DspOutput(Mock(), self.settings)
        output.open(self.fmt)
        phase = np.arange(4800) * 2*np.pi*1000/48000
        samples = np.column_stack((np.sin(phase), np.zeros_like(phase))) * (2**30)
        with self.assertLogs("audio.eq", level="WARNING") as captured:
            output.write(encode(samples, 32))
            output.write(encode(samples, 32))
            output.close()
        self.assertIn("DSP clipping: profile=boost rate=48000 Hz", captured.output[0])
        self.assertEqual(len(captured.output), 2)



class DspRoutingTest(unittest.IsolatedAsyncioTestCase):
    async def test_command_works_for_both_sources(self):
        settings = load_dsp(Path(__file__).resolve().parents[1] / "config.example/dsp.yaml")
        manager = SourceManager(Mock(), {}, AsyncMock(), dsp=settings)
        command = AsyncMock()
        service = Mock(get_controller=Mock(return_value=None), transport=command)
        player = PlayerController(manager, QobuzMediaSource(manager, service, lambda: None))
        await player.set_dsp(enabled=True)
        self.assertEqual(settings.active, "loudness")
        manager.active = "radio"
        await player.toggle_dsp()
        self.assertIsNone(settings.active)
        command.assert_not_awaited()


    async def test_console_requires_named_profile_or_off(self):
        settings = load_dsp(Path(__file__).resolve().parents[1] / "config.example/dsp.yaml")
        settings.profiles["other"] = Profile(-3, ())
        manager = SourceManager(Mock(), {}, AsyncMock(), dsp=settings)
        service = Mock(get_controller=Mock(return_value=None), transport=AsyncMock())
        player = PlayerController(manager, QobuzMediaSource(manager, service, lambda: None))
        console = Console(player)
        with redirect_stdout(io.StringIO()) as output:
            await console.command("dsp")
            self.assertIn("off (bit-perfect bypass)", output.getvalue())
            for invalid in ("dsp on", "dsp toggle", "dsp unknown"):
                await console.command(invalid)
                self.assertIsNone(settings.active)
            await console.command("dsp other")
            self.assertEqual(settings.active, "other")
            manager.active = "radio"
            await console.command("dsp loudness")
            self.assertEqual(settings.active, "loudness")
            await console.command("dsp toggle")
            self.assertEqual(settings.active, "loudness")
            await console.command("dsp off")
            self.assertIsNone(settings.active)
            self.assertIn("Use dsp <profile> or dsp off", output.getvalue())
        service.transport.assert_not_awaited()
