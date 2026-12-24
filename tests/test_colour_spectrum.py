import unittest
from PIL import Image
from artwork_spectrum import ArtworkSpectrumRenderer
from streamdeck_endpoint import StreamDeckSettings, next_display_mode

class ColourSpectrumTest(unittest.TestCase):
    def test_colours_and_artwork_independence(self):
        colours = StreamDeckSettings().spectrum_colours
        renderer = ArtworkSpectrumRenderer((72, 72), 80, colours)
        tiles = renderer.render([1, 0, 0, 0, 0], None)
        self.assertEqual(tiles[0].getpixel((0, 0)), (255, 48, 48))
        self.assertEqual(tiles[1].getpixel((0, 0)), (51, 30, 0))
        self.assertIsNone(renderer.render([1, 0, 0, 0, 0], Image.new("RGB", (10, 10))))
    def test_cycle(self):
        self.assertEqual(next_display_mode("spectrum"), "spectrum_colour")
        self.assertEqual(next_display_mode("spectrum_colour"), "now_playing")
