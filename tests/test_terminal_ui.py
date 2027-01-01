import unittest
from control_model import PlayerState, SourceState, Status, Track
from terminal_ui import now_playing, timeline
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


    def test_dsp_indicator_always_visible(self):
        for source in ("qobuz", "radio", "capture"):
            for status in (Status.PLAYING, Status.PAUSED, Status.LOADING,
                           Status.RECONNECTING, Status.STOPPED):
                with self.subTest(source=source, status=status):
                    active = SourceState(source, status, track=Track("1", title="Track", duration_ms=120000))
                    for enabled, label in ((True, "DSP: loudness"), (False, "DSP: off")):
                        state = PlayerState(active, (source,), "loudness", enabled, ("loudness",))
                        parts = now_playing(state, 80)
                        text = "".join(value for _, value in parts)
                        self.assertTrue(text.endswith(label))
                        self.assertEqual(get_cwidth(text), 80)
                        self.assertTrue(parts[-1][0])

    def test_dsp_indicator_narrow_and_plain(self):
        state = PlayerState(SourceState("capture", Status.STOPPED), ("capture",),
                            "超長いプロファイル名", True, ())
        for columns in (1, 8, 16, 30, 80):
            parts = now_playing(state, columns, False)
            text = "".join(value for _, value in parts)
            self.assertLessEqual(get_cwidth(text), columns)
            self.assertTrue(all(not style for style, _ in parts))
            if columns >= 5:
                self.assertIn("DSP:", text)

    def test_dsp_indicator_retains_playback_info(self):
        active = SourceState("qobuz", Status.PLAYING,
                             track=Track("1", title="Track title", duration_ms=120000),
                             position_ms=30000)
        state = PlayerState(active, ("qobuz",), "loudness", True, ("loudness",))
        text = "".join(value for _, value in now_playing(state, 80))
        self.assertIn("00:30", text)
        self.assertIn("−01:30", text)
        self.assertIn("Track title", text)
        self.assertTrue(text.endswith("DSP: loudness"))
