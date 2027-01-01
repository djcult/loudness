import asyncio
from contextlib import asynccontextmanager
import importlib.util
import unittest
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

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
        self.latest = None

    @asynccontextmanager
    async def subscribe(self):
        if self.latest is not None and self.events.empty():
            self.events.put_nowait(self.latest)
        yield self.events

    def publish(self, snapshot):
        self.latest = snapshot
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

    def test_artwork_shading_keeps_bottom_row_at_original_brightness(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        renderer = NowPlayingRenderer((72, 72))
        cover = Image.new("RGB", (300, 300), (200, 100, 40))
        with patch.object(renderer, "_title_mask", return_value=Image.new("L", (10, 10), 255)):
            tiles = renderer.render("TITLE", cover, 0)
        for tile in tiles[:10]:
            self.assertEqual(tile.getpixel((0, 0)), (70, 35, 14))
        for tile in tiles[10:]:
            self.assertEqual(tile.getpixel((0, 0)), (200, 100, 40))
        self.assertEqual(tiles[12].getpixel((36, 36)), (102, 102, 102))
        # No artwork: keep the existing dark fallback without extra shading.
        fallback = renderer.render("TITLE", None, 0)
        self.assertTrue(all(tile.getpixel((0, 0)) == (16, 16, 16) for tile in fallback))

    def test_title_has_black_outline_on_bright_artwork(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        renderer = NowPlayingRenderer((72, 72), text_colour="#666666")
        artwork = Image.new("RGB", (300, 300), "white")
        tiles = renderer.render("I", artwork, 0)
        pixels = list(tiles[12].getdata())
        self.assertIn((0, 0, 0), pixels)
        self.assertIn((102, 102, 102), pixels)
        self.assertIn((255, 255, 255), pixels)
        # Cached mask includes padding for the stroke around the glyph.
        self.assertEqual(renderer._text.getpixel((0, 0)), 0)
        self.assertIsNone(renderer.render("I", artwork, 1))

    def test_configurable_background_shading(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        from streamdeck_endpoint import load_streamdeck_settings
        artwork = Image.new("RGB", (300, 300), (200, 100, 40))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "streamdeck.yaml"
            for percent, expected in ((0, (200, 100, 40)), (50, (100, 50, 20)),
                                      (100, (0, 0, 0))):
                path.write_text(f"background_shading_percent: {percent}\n")
                settings = load_streamdeck_settings(path)
                renderer = NowPlayingRenderer((72, 72),
                    background_shading_percent=settings.background_shading_percent)
                tiles = renderer.render("", artwork, 0)
                self.assertTrue(all(t.getpixel((0, 0)) == expected for t in tiles[:10]))
                self.assertTrue(all(t.getpixel((0, 0)) == (200, 100, 40) for t in tiles[10:]))
            for bad in ("-1", "101", "true", ".nan"):
                path.write_text("background_shading_percent: " + bad)
                with self.assertRaises(ValueError):
                    load_streamdeck_settings(path)

    def test_configurable_outline(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        from streamdeck_endpoint import load_streamdeck_settings
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "streamdeck.yaml"
            path.write_text('track_text_outline_colour: "#FF0000"\ntrack_text_outline_width: 2\n')
            settings = load_streamdeck_settings(path)
            artwork = Image.new("RGB", (300, 300), "white")
            for width in (settings.track_text_outline_width, 0):
                renderer = NowPlayingRenderer((72, 72),
                    outline_colour=settings.track_text_outline_colour, outline_width=width)
                pixels = list(renderer.render("I", artwork, 0)[12].getdata())
                self.assertEqual((255, 0, 0) in pixels, bool(width))
            for bad in ("-1", "9", "true", "1.5"):
                path.write_text("track_text_outline_width: " + bad)
                with self.assertRaises(ValueError):
                    load_streamdeck_settings(path)
            path.write_text('track_text_outline_colour: "red"')
            with self.assertRaises(ValueError):
                load_streamdeck_settings(path)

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

    def test_marquee_uses_virtual_key_gaps(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        renderer = NowPlayingRenderer((72, 72), gap=30)
        # Width forces left alignment at x=padding. Put a title pixel in
        # the gap and another at the first pixel of the next physical key.
        mask = Image.new("L", (480, 72))
        mask.putpixel((72 - renderer.padding, 20), 255)
        mask.putpixel((102 - renderer.padding, 20), 255)
        with patch.object(renderer, "_title_mask", return_value=mask):
            tiles = renderer.render("title", None, 0)
        self.assertEqual(tiles[11].getpixel((0, 20)), (102, 102, 102))
        self.assertEqual(sum(pixel == (102, 102, 102)
                             for tile in tiles[-5:] for pixel in tile.getdata()), 1)

    def test_japanese_uses_distinct_glyphs_and_latin_keeps_block_font(self):
        from now_playing import CJK_FONT, NowPlayingRenderer, needs_cjk_font
        from pathlib import Path
        self.assertTrue(needs_cjk_font("埒"))
        self.assertTrue(needs_cjk_font("東京の音楽 MIX"))
        self.assertTrue(needs_cjk_font("カタカナ"))
        self.assertFalse(needs_cjk_font("EVERYTHING IN ITS RIGHT PLACE"))
        renderer = NowPlayingRenderer((72, 72))
        self.assertIs(renderer._font_for("TITLE"), renderer.font)
        if not Path(CJK_FONT).exists():
            self.skipTest("Install fonts-noto-cjk for actual Japanese glyph test")
        font = renderer._font_for("東京")
        self.assertEqual(font.getname()[0], "Noto Sans CJK JP")
        self.assertNotEqual(renderer._title_mask("埒").tobytes(),
                            renderer._title_mask("猫").tobytes())

    def test_missing_japanese_font_does_not_break_latin_render(self):
        from now_playing import NowPlayingRenderer
        renderer = NowPlayingRenderer((72, 72))
        with patch("now_playing.CJK_FONT", "/missing/font.ttc"):
            with self.assertLogs("loudness.streamdeck", level="WARNING"):
                self.assertIs(renderer._font_for("東京"), renderer.font)
        self.assertEqual(len(renderer.render("title", None, 0)), 15)

    def test_pause_at_both_ends(self):
        from now_playing import marquee_offset
        self.assertEqual(marquee_offset(100, 1, speed=50, start_hold=2, end_hold=2), 0)
        self.assertEqual(marquee_offset(100, 3, speed=50, start_hold=2, end_hold=2), 50)
        self.assertEqual(marquee_offset(100, 5, speed=50, start_hold=2, end_hold=2), 100)
        self.assertEqual(marquee_offset(100, 6, speed=50, start_hold=2, end_hold=2), 0)

    def test_configured_end_hold(self):
        from now_playing import marquee_offset, NowPlayingRenderer
        from streamdeck_endpoint import load_streamdeck_settings
        settings = load_streamdeck_settings()
        self.assertEqual(settings.scroll_end_hold_seconds, 3.0)
        self.assertEqual(settings.scroll_fps, 24)
        self.assertEqual(settings.scroll_speed_px_per_second, 48)
        self.assertEqual(marquee_offset(96, 7.49), 96)
        self.assertEqual(marquee_offset(96, 7.5), 0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "streamdeck.yaml"
            path.write_text("scroll_start_hold_seconds: 1\nscroll_end_hold_seconds: 5\n")
            settings = load_streamdeck_settings(path)
            renderer = NowPlayingRenderer((72, 72), start_hold=settings.scroll_start_hold_seconds,
                                          end_hold=settings.scroll_end_hold_seconds)
            self.assertEqual(marquee_offset(96, 7.99, start_hold=renderer.start_hold,
                                            end_hold=renderer.end_hold), 96)
            self.assertEqual(marquee_offset(96, 8, start_hold=renderer.start_hold,
                                            end_hold=renderer.end_hold), 0)
            for bad in ("-1", ".nan", "true", "'four'"):
                path.write_text("scroll_end_hold_seconds: " + bad)
                with self.assertRaises(ValueError):
                    load_streamdeck_settings(path)

    def test_custom_animation_cadence_and_speed(self):
        from streamdeck_endpoint import frame_delay, load_streamdeck_settings
        from now_playing import marquee_offset
        self.assertAlmostEqual(frame_delay(10, 10.01, 24), 1 / 24 - .01)
        self.assertEqual(frame_delay(10, 10.1, 24), 0)
        self.assertEqual(marquee_offset(200, 3.5, speed=48), 48)
        self.assertEqual(marquee_offset(200, 3.5, speed=24), 24)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "streamdeck.yaml"
            path.write_text("scroll_fps: 30\nscroll_speed_px_per_second: 36\n")
            settings = load_streamdeck_settings(path)
            self.assertEqual(settings.scroll_fps, 30)
            self.assertEqual(settings.scroll_speed_px_per_second, 36)
            path.write_text("scroll_fps: 0\n")
            with self.assertRaises(ValueError):
                load_streamdeck_settings(path)

    def test_configurable_title_colour(self):
        from PIL import Image
        from now_playing import NowPlayingRenderer
        from streamdeck_endpoint import load_streamdeck_settings
        self.assertEqual(load_streamdeck_settings().track_text_colour, "#666666")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "streamdeck.yaml"
            path.write_text('track_text_colour: "#1234ab"\n')
            settings = load_streamdeck_settings(path)
            renderer = NowPlayingRenderer((72, 72), text_colour=settings.track_text_colour)
            with patch.object(renderer, "_title_mask", return_value=Image.new("L", (10, 10), 255)):
                tiles = renderer.render("title", None, 0)
            self.assertIn((18, 52, 171), list(tiles[12].getdata()))
            path.write_text('track_text_colour: "red"\n')
            with self.assertRaises(ValueError):
                load_streamdeck_settings(path)

    def test_changed_tiles_only_sent(self):
        from PIL import Image
        output = DeckOutput()
        output.deck = Mock()
        output.to_native = lambda deck, tile: tile.tobytes()
        output.key_size = (72, 72)
        output.set_mode("now_playing")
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
        station_artwork = object()
        downloads = []

        async def download(http, url):
            downloads.append(url)
            if url == "https://old":
                first_started.set()
                try:
                    await asyncio.Future()
                finally:
                    first_cancelled.set()
            if url == "https://station":
                return station_artwork
            if url == "https://missing":
                return None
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
                # Radio uses the same download and cache path as Qobuz.
                player.publish(state("Groove Salad", "https://new", source="radio"))
                await until(lambda: any(c.args[:2] == ("Groove Salad", artwork)
                                        for c in output.show.call_args_list))
                player.publish(state("NTS 1", "https://station", source="radio"))
                await until(lambda: any(c.args[:2] == ("NTS 1", station_artwork)
                                        for c in output.show.call_args_list))
                player.publish(state("NTS 2", "https://station", source="radio"))
                await until(lambda: any(c.args[:2] == ("NTS 2", station_artwork)
                                        for c in output.show.call_args_list))
                self.assertEqual(downloads.count("https://station"), 1)
                player.publish(state("Unavailable artwork", "https://missing", source="radio"))
                await until(lambda: "https://missing" in downloads)
                await until(lambda: any(c.args[:2] == ("Unavailable artwork", None)
                                        for c in output.show.call_args_list))
                player.publish(state("Pure Lounge", source="radio"))
                await until(lambda: any(c.args[:2] == ("Pure Lounge", None)
                                        for c in output.show.call_args_list))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        output.close.assert_called_once()

    async def until(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(.005)
        await asyncio.wait_for(wait(), 2)

    async def test_missing_device_retries_with_fresh_handle_and_restores_state(self):
        from StreamDeck.Transport.Transport import TransportError
        player = Player()
        player.display_mode = "spectrum_title"
        player.next = AsyncMock()
        player.publish(state("Current track"))
        missing, interrupted, recovered = Mock(), Mock(), Mock()
        missing.open.side_effect = TransportError("Could not open HID device.")
        interrupted.show.side_effect = TransportError("Failed to write out report (-1)")
        with patch("streamdeck_endpoint.DeckOutput",
                   side_effect=[missing, interrupted, recovered]) as create, patch(
                       "streamdeck_endpoint.RECONNECT_SECONDS", .01), self.assertLogs(
                           "loudness.streamdeck", level="INFO") as logs:
            task = asyncio.create_task(run_streamdeck(player))
            try:
                await self.until(lambda: recovered.show.called)
                self.assertFalse(task.done())
                self.assertEqual(create.call_count, 3)
                missing.close.assert_called_once()
                interrupted.close.assert_called_once()
                recovered.set_mode.assert_called_once_with("spectrum_title")
                self.assertEqual(recovered.show.call_args.args[0][1], "Current track")
                # Ignore a queued callback from the previous handle and accept
                # button presses from the freshly registered callback.
                interrupted.set_key_handler.call_args.args[0](2, True)
                recovered.set_key_handler.call_args.args[0](2, True)
                await self.until(lambda: player.next.await_count == 1)
                player.next.assert_awaited_once()
                self.assertTrue(any("Failed to write out report (-1)" in line
                                    and "render/write" in line for line in logs.output))
                self.assertTrue(any("Could not open HID device" in line
                                    and "during open" in line for line in logs.output))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        recovered.close.assert_called_once()

    async def test_health_check_recovers_static_display_and_cancel_stops_retry(self):
        from StreamDeck.Transport.Transport import TransportError
        player = Player()
        # No current track, so startup screen remains static without writes.
        stale, recovered = Mock(), Mock()
        stale.check_connection.side_effect = TransportError("HID handle closed")
        with patch("streamdeck_endpoint.RECONNECT_SECONDS", .01), patch(
                "streamdeck_endpoint.HEALTH_CHECK_SECONDS", .01), patch(
                "streamdeck_endpoint.DeckOutput", side_effect=[stale, recovered]):
            task = asyncio.create_task(run_streamdeck(player))
            try:
                await self.until(lambda: recovered.open.called)
                stale.show.assert_not_called()
                stale.close.assert_called_once()
                self.assertFalse(task.done())
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        recovered.close.assert_called_once()

        missing = Mock()
        missing.open.side_effect = TransportError("No compatible 15-key Stream Deck")
        with patch("streamdeck_endpoint.RECONNECT_SECONDS", 60):
            task = asyncio.create_task(run_streamdeck(player, missing))
            try:
                await self.until(lambda: missing.close.called)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        missing.open.assert_called_once()
        missing.close.assert_called_once()

    def test_health_check_detects_closed_or_detached_handle(self):
        from StreamDeck.Transport.Transport import TransportError
        output = DeckOutput()
        output.deck = Mock()
        output.deck.is_open.return_value = False
        with self.assertRaisesRegex(TransportError, "handle closed"):
            output.check_connection()
        output.deck.is_open.return_value = True
        output.deck.connected.return_value = False
        with self.assertRaisesRegex(TransportError, "no longer connected"):
            output.check_connection()
        output.deck.connected.return_value = True
        output.check_connection()
