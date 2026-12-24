import unittest
import numpy as np
from PIL import Image
from artwork_spectrum import band_levels, ArtworkSpectrumRenderer

class SpectrumTests(unittest.TestCase):
    def test_frequency_bands(self):
        rate = 48000
        t = np.arange(rate // 10) / rate
        for i, hz in enumerate((50, 160, 640, 2500, 10000)):
            x = np.sin(2 * np.pi * hz * t)
            self.assertEqual(np.argmax(band_levels(np.stack((x, -x), axis=1), rate)), i)
        self.assertTrue(np.all(band_levels(np.zeros((4800, 2)), rate) == 0))

    def test_artwork(self):
        r = ArtworkSpectrumRenderer((72, 72))
        art = Image.new("RGB", (300, 300), (200, 100, 50))
        tiles = r.render((0, 1, .5, 0, 0), art)
        self.assertTrue(all(abs(a-b) <= 1 for a,b in zip(tiles[0].getpixel((0, 0)), (40, 20, 10))))
        self.assertEqual(tiles[1].getpixel((0, 0)), (200, 100, 50))
        self.assertEqual(tiles[12].getpixel((0, 0)), (200, 100, 50))
        self.assertIsNone(r.render((0, 1, .5, 0, 0), art))
