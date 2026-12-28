import unittest
from audio.decoder import DecoderError
from sources import radio_error_detail


class RadioDiagnosticTests(unittest.TestCase):
    def test_safe_decoder_detail(self):
        message = "PyAV 16.1.0 https open failed (HTTPNotFoundError, errno=404 FFmpeg, CA=explicit)"
        self.assertIn(message, radio_error_detail(DecoderError(message)))

    def test_arbitrary_detail_not_exposed(self):
        self.assertNotIn("secret", radio_error_detail(DecoderError("secret")))

    def test_unicode_detail(self):
        exc = UnicodeDecodeError("utf-8", b"secret\xff", 6, 7, "invalid")
        detail = radio_error_detail(exc)
        self.assertIn("encoding=utf-8 bytes=6:7", detail)
        self.assertNotIn("secret", detail)
