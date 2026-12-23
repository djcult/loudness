import asyncio
from contextlib import asynccontextmanager
import importlib.util
import unittest
from unittest.mock import Mock, patch

from control_model import PlayerState, SourceState, Status, Track
from streamdeck_endpoint import run_streamdeck, DeckOutput

PIL_AVAILABLE = importlib.util.find_spec("PIL") is not None


def state(title, url="", source="qobuz"):
    track = Track(title, title, "ARTIST HIDDEN", "ALBUM HIDDEN", url) if title else None
    return PlayerState(SourceState(source, Status.PLAYING, track=track),
                       ("qobuz", "radio"), None, False, ())


class Player:
    def __init__(self):
        self.events = asyncio.Queue(maxsize=1)

    @asynccontextmanager
    async def subscribe(self):
        yield self.events

    def publish(self, snapshot):
        if self.events.full():
            self.events.get_nowait()
        self.events.put_nowait(snapshot)


@unittest.skipUnless(PIL_AVAILABLE, "Install the streamdeck extra for rendering tests")
class MarqueeTest(unittest.TestCase):
    def test_mosaic_physical_gaps(self):
        from PIL import Image
        from now_playing import canvas_size, slice_tiles
        self.assertEqual(canvas_size((72, 72)), (480, 276))
        im = Image.new("RGB", (480, 276))
        im.putpixel((102, 102), (23, 45, 67))
        tiles = slice_tiles(im, (72, 72))
        self.assertEqual(len(tiles), 15)
        self.assertEqual(tiles[6].getpixel((0, 0)), (23, 45, 67))

    def test_only_bottom_row_changes_and_short_titles_are_static(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        renderer = NowPlayingRenderer((72, 72))
        cover = Image.new("RGB", (300, 300), "blue")
        before = renderer.render("", cover, 0)
        first = renderer.render("song", cover, 0)
        self.assertEqual(len(first), 15)
        self.assertEqual([x.tobytes() for x in first[:10]],
                         [x.tobytes() for x in before[:10]])
        self.assertIsNone(renderer.render("SONG", cover, 100))
        self.assertNotEqual(first[12].tobytes(), before[12].tobytes())
        long_title = "Everything in its right place and a very long track name"
        opening = renderer.render(long_title, cover, 0)
        self.assertIsNone(renderer.render(long_title, cover, 1))
        moving = renderer.render(long_title, cover, 4)
        self.assertEqual([x.tobytes() for x in opening[:10]],
                         [x.tobytes() for x in moving[:10]])
        self.assertNotEqual(opening[-3].tobytes(), moving[-3].tobytes())

    def test_pause_at_both_ends(self):
        from now_playing import marquee_offset
        self.assertEqual(marquee_offset(100, 1, speed=50, hold=2), 0)
        self.assertEqual(marquee_offset(100, 3, speed=50, hold=2), 50)
        self.assertEqual(marquee_offset(100, 5, speed=50, hold=2), 100)
        self.assertEqual(marquee_offset(100, 6, speed=50, hold=2), 0)

    def test_changed_tiles_only_sent(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        output = DeckOutput()
        output.deck = Mock()
        output.to_native = lambda deck, tile: tile.tobytes()
        output.renderer = NowPlayingRenderer((72, 72))
        cover = Image.new("RGB", (500, 500), "red")
        output.show("Title", cover, 0)
        self.assertEqual(output.deck.set_key_image.call_count, 15)
        output.show("Title", cover, 1)
        self.assertEqual(output.deck.set_key_image.call_count, 15)
        output.show("Different title", cover, 0)
        self.assertTrue(all(call.args[0] >= 10
                            for call in output.deck.set_key_image.call_args_list[15:]))
        output.deck.set_key_callback.assert_not_called()


class EndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_ignores_stale_artwork_and_only_observes_state(self):
        player = Player()
        output = Mock()
        first_started = asyncio.Event()
        first_cancelled = asyncio.Event()
        artwork = object()

        async def download(http, url):
            if url == "https://old":
                first_started.set()
                try:
                    await asyncio.Future()
                finally:
                    first_cancelled.set()
            return artwork

        async def until(predicate):
            async def wait():
                while not predicate():
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait(), 2)

        player.publish(state("First", "https://old"))
        with patch("streamdeck_endpoint.download_artwork", side_effect=download):
            task = asyncio.create_task(run_streamdeck(player, output))
            try:
                await asyncio.wait_for(first_started.wait(), 1)
                player.publish(state("Second", "https://new"))
                await until(lambda: any(c.args[:2] == ("Second", artwork)
                                        for c in output.show.call_args_list))
                self.assertTrue(first_cancelled.is_set())
                player.publish(state("Pure Lounge", source="radio"))
                await until(lambda: any(c.args[:2] == ("Pure Lounge", None)
                                        for c in output.show.call_args_list))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        output.close.assert_called_once()

    async def test_missing_device_is_nonfatal(self):
        output = Mock()
        output.open.side_effect = RuntimeError("No device")
        await run_streamdeck(Player(), output)
        output.close.assert_called_once()
