import unittest
from control_model import SourceState, Status, Track
from terminal_ui import timeline
from prompt_toolkit.utils import get_cwidth


class TimelineTests(unittest.TestCase):
    def test_known_duration(self):
        state = SourceState("qobuz", Status.PLAYING,
                            track=Track("1", duration_ms=120000), position_ms=30000)
        parts = timeline(state, 80)
        text = "".join(value for _, value in parts)
        self.assertIn("00:30", text)
        self.assertIn("−01:30", text)
        self.assertLessEqual(get_cwidth(text), 80)
        self.assertTrue(any("#" in style for style, _ in parts))

    def test_plain_live_and_narrow(self):
        state = SourceState("radio", Status.PLAYING,
                            track=Track("1", title="Radio"), position_ms=1000)
        parts = timeline(state, 30, False)
        self.assertIn("LIVE", "".join(value for _, value in parts))
        self.assertTrue(all(not style for style, _ in parts))
        self.assertLessEqual(get_cwidth("".join(v for _, v in timeline(state, 8))), 8)

    def test_live_bitrate(self):
        from audio.pcm import PcmFormat
        for fmt, expected in (
            (PcmFormat(44100, 2, 32, source_bitrate=256000, measured_bitrate=847000), "847 kbps"),
            (PcmFormat(44100, 2, 32, source_bitrate=256000), "~256 kbps"),
            (None, "— kbps"),
        ):
            with self.subTest(expected=expected):
                state = SourceState("radio", Status.PLAYING, track=Track("1"),
                                    audio_format=fmt)
                text = "".join(value for _, value in timeline(state, 80))
                self.assertIn(expected, text)
                self.assertIn("LIVE", text)
                self.assertNotIn("00:00", text)

    def test_capture_format_timeline(self):
        from audio.pcm import PcmFormat
        for fmt, expected in (
            (PcmFormat(44100, 2, 16), "44.1 kHz / 16-bit"),
            (PcmFormat(48000, 2, 32, source_bits=24), "48 kHz / 24-bit"),
            (None, "— kHz / —-bit"),
        ):
            with self.subTest(expected=expected):
                state = SourceState("capture", Status.PLAYING,
                                    track=Track("input", title="FM1"), audio_format=fmt)
                text = "".join(value for _, value in timeline(state, 80))
                self.assertIn("LIVE", text)
                self.assertIn(expected, text)
                self.assertNotIn("00:00", text)
                self.assertNotIn("kbps", text)
                self.assertLessEqual(get_cwidth(text), 80)
                self.assertLessEqual(get_cwidth("".join(v for _, v in timeline(state, 8))), 8)
