import unittest
from streamdeck_endpoint import next_display_mode
from now_playing import NowPlayingRenderer
from PIL import Image

class DisplayModeTests(unittest.TestCase):
    def test_cycle(self):
        self.assertEqual(next_display_mode("now_playing"), "spectrum_title")
        self.assertEqual(next_display_mode("spectrum_title"), "spectrum")
        self.assertEqual(next_display_mode("spectrum"), "spectrum_colour")
        self.assertEqual(next_display_mode("spectrum_colour"), "now_playing")

    def test_overlay_preserves_upper_tiles(self):
        r = NowPlayingRenderer((72, 72), text_colour="#FFFFFF")
        tiles = [Image.new("RGB", (72, 72)) for _ in range(15)]
        result = r.overlay_title("HELLO", list(tiles), 0)
        self.assertTrue(all(result[i] is tiles[i] for i in range(10)))
        self.assertTrue(any(result[i].getbbox() for i in range(10, 15)))
