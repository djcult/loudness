"""Optional Stream Deck endpoint. Observes PlayerController; never sends commands."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import math
import re
from pathlib import Path
from io import BytesIO
import logging

import aiohttp
import yaml

log = logging.getLogger("loudness.streamdeck")
MAX_ARTWORK_BYTES = 4_000_000
MAX_ARTWORK_PIXELS = 16_000_000
DEFAULT_FPS = 24
DISPLAY_MODES = ("now_playing", "spectrum_title", "spectrum")


def next_display_mode(mode):
    return DISPLAY_MODES[(DISPLAY_MODES.index(mode) + 1) % len(DISPLAY_MODES)]


@dataclass(frozen=True)
class StreamDeckSettings:
    scroll_start_hold_seconds: float = 2.5
    scroll_end_hold_seconds: float = 3.0
    scroll_fps: float = DEFAULT_FPS
    scroll_speed_px_per_second: float = 48.0
    track_text_colour: str = "#666666"
    track_text_outline_colour: str = "#000000"
    track_text_outline_width: int = 2
    background_shading_percent: float = 65
    display_mode: str = "now_playing"
    spectrum_fps: float = 40
    spectrum_shading_percent: float = 80
    spectrum_attack_ms: float = 15
    spectrum_decay_ms: float = 100
    spectrum_floor_db: float = -60
    spectrum_ceiling_db: float = -12


def load_streamdeck_settings(path=None):
    defaults = StreamDeckSettings()
    if path is None:
        return defaults
    with Path(path).open() as file:
        data = yaml.safe_load(file)
    if not isinstance(data, dict):
        raise ValueError("Stream Deck configuration must be a mapping")

    def number(name, default, low, high):
        value = data.get(name, default)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not low <= value <= high):
            raise ValueError(f"{name} must be a number between {low} and {high}")
        return float(value)

    def colour(name, default):
        value = data.get(name, default)
        if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            raise ValueError(f"{name} must be a quoted #RRGGBB hex colour")
        return value

    width = data.get("track_text_outline_width", defaults.track_text_outline_width)
    if type(width) is not int or not 0 <= width <= 8:
        raise ValueError("track_text_outline_width must be an integer between 0 and 8")

    mode = data.get("display_mode", defaults.display_mode)
    if mode not in DISPLAY_MODES:
        raise ValueError("display_mode must be now_playing, spectrum_title or spectrum")
    return StreamDeckSettings(
        number("scroll_start_hold_seconds", defaults.scroll_start_hold_seconds, 0, 60),
        number("scroll_end_hold_seconds", defaults.scroll_end_hold_seconds, 0, 60),
        number("scroll_fps", defaults.scroll_fps, 1, 60),
        number("scroll_speed_px_per_second", defaults.scroll_speed_px_per_second, 1, 240),
        colour("track_text_colour", defaults.track_text_colour),
        colour("track_text_outline_colour", defaults.track_text_outline_colour),
        width,
        number("background_shading_percent", defaults.background_shading_percent, 0, 100),
        mode,
        number("spectrum_fps", 40, 1, 60),
        number("spectrum_shading_percent", 80, 0, 100),
        number("spectrum_attack_ms", 15, 1, 500),
        number("spectrum_decay_ms", 100, 1, 2000),
        number("spectrum_floor_db", -60, -100, -30),
        number("spectrum_ceiling_db", -12, -29, 0),
    )


def frame_delay(frame_started, now, fps):
    """Account for render/USB time; do not accumulate or replay late frames."""
    return max(0.0, 1.0 / fps - max(0.0, now - frame_started))


async def native_call(fn, *args):
    # Finish a running USB operation before closing/resetting the deck.
    work = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


def decode_artwork(data):
    from PIL import Image
    with Image.open(BytesIO(data)) as source:
        if source.width * source.height > MAX_ARTWORK_PIXELS:
            raise ValueError("Artwork too large")
        source.thumbnail((1024, 1024))
        return source.convert("RGB")


async def download_artwork(http, url):
    if not url.startswith(("https://", "http://")):
        return None
    try:
        async with http.get(url) as response:
            response.raise_for_status()
            if response.content_length and response.content_length > MAX_ARTWORK_BYTES:
                raise ValueError("Artwork too large")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > MAX_ARTWORK_BYTES:
                    raise ValueError("Artwork too large")
        return await asyncio.to_thread(decode_artwork, data)
    except Exception as exc:
        # Avoid logging signed artwork URLs or response bodies.
        log.warning("Artwork unavailable (%s)", type(exc).__name__)
        return None


class DeckOutput:
    def __init__(self, settings=None):
        self.settings = settings or StreamDeckSettings()
        self.deck = None
        self.previous = [None] * 15
        self.previous_tiles = [None] * 15
        self.renderer = None

    def open(self):
        from StreamDeck.DeviceManager import DeviceManager
        from StreamDeck.ImageHelpers import PILHelper
        from now_playing import NowPlayingRenderer
        settings = self.settings
        decks = DeviceManager().enumerate()
        deck = next((d for d in decks if d.key_count() == 15
                     and d.key_layout() == (3, 5)), None)
        if deck is None:
            raise RuntimeError("No compatible 15-key Stream Deck")
        deck.open()
        self.deck = deck
        self.to_native = PILHelper.to_native_format
        self.key_size = deck.key_image_format()["size"]
        self.set_mode(settings.display_mode)
        deck.reset()
        deck.set_brightness(50)

    def set_mode(self, mode):
        from now_playing import NowPlayingRenderer
        settings = self.settings
        self.mode = mode
        self.renderer = NowPlayingRenderer(
            self.key_size,
            start_hold=settings.scroll_start_hold_seconds,
            end_hold=settings.scroll_end_hold_seconds,
            speed=settings.scroll_speed_px_per_second,
            text_colour=settings.track_text_colour,
            outline_colour=settings.track_text_outline_colour,
            outline_width=settings.track_text_outline_width,
            background_shading_percent=settings.background_shading_percent)
        if mode != "now_playing":
            from artwork_spectrum import ArtworkSpectrumRenderer
            self.spectrum_renderer = ArtworkSpectrumRenderer(self.key_size, settings.spectrum_shading_percent)
        self.previous_tiles = [None] * 15

    def show_startup(self):
        from PIL import Image, ImageOps
        from now_playing import canvas_size, slice_tiles
        if not hasattr(self, "_startup_tiles"):
            size = canvas_size(self.key_size)
            try:
                with Image.open(Path(__file__).resolve().parent / "assets" / "loudness.png") as image:
                    canvas = ImageOps.pad(image.convert("RGB"), size, method=Image.Resampling.NEAREST, color="black")
            except OSError:
                canvas = Image.new("RGB", size, "black")
                log.warning("Startup logo missing: assets/loudness.png")
            self._startup_tiles = slice_tiles(canvas, self.key_size)
        self._send_tiles(self._startup_tiles)

    def show(self, title, artwork, elapsed):
        if self.mode == "now_playing":
            tiles = self.renderer.render(title, artwork, elapsed)
        else:
            levels, name = title
            tiles = self.spectrum_renderer.render(levels, artwork, elapsed)
            if self.mode == "spectrum_title":
                tiles = self.renderer.overlay_title(name, list(self.spectrum_renderer.tiles), elapsed)

        self._send_tiles(tiles)

    def _send_tiles(self, tiles):
        if tiles is None:
            return
        for i, tile in enumerate(tiles):
            # Compare pixels before encoding; unchanged rows need no USB writes.
            if tile is self.previous_tiles[i]:
                continue
            pixels = tile.tobytes()
            if pixels != self.previous[i]:
                self.deck.set_key_image(i, self.to_native(self.deck, tile))
                self.previous[i] = pixels
            self.previous_tiles[i] = tile

    def close(self):
        if self.deck is not None:
            try:
                self.deck.reset()
            finally:
                self.deck.close()
                self.deck = None


async def run_streamdeck(player, output=None, config_path=None):
    """Consume latest snapshots at a display cadence; audio never waits for USB."""
    artwork_task = None
    cache = OrderedDict()
    artwork = None
    art_url = None
    title = ""
    identity = None
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        settings = load_streamdeck_settings(config_path)
        output = output if output is not None else DeckOutput(settings)
        mode = settings.display_mode
        fps = settings.scroll_fps if mode == "now_playing" else settings.spectrum_fps
        await native_call(output.open)
        startup = hasattr(output, "show_startup")
        if startup:
            await native_call(output.show_startup)
        log.info("Stream Deck now playing display ready (display only, target %.1f FPS)",
                 fps)
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as http, player.subscribe() as events:
            while True:
                frame_started = loop.time()
                try:
                    state = events.get_nowait().active
                except asyncio.QueueEmpty:
                    pass
                else:
                    track = state.track
                    current = (state.source, track.id, track.title) if track else None
                    if current != identity:
                        identity = current
                        title = (track.title or "") if track else ""
                        started = loop.time()
                    url = (track.artwork_url or "") if track else ""
                    if url != art_url:
                        if artwork_task:
                            artwork_task.cancel()
                            await asyncio.gather(artwork_task, return_exceptions=True)
                            artwork_task = None
                        art_url = url
                        artwork = cache.get(url)
                        if artwork is not None:
                            cache.move_to_end(url)
                        elif url:
                            artwork_task = asyncio.create_task(download_artwork(http, url))
                if artwork_task and artwork_task.done():
                    artwork = artwork_task.result()
                    artwork_task = None
                    if artwork is not None:
                        cache[art_url] = artwork
                        if len(cache) > 4:
                            cache.popitem(last=False)
                requested = getattr(player, "display_mode", None) or settings.display_mode
                if requested != mode:
                    await native_call(output.set_mode, requested)
                    mode = requested
                    started = loop.time()
                fps = settings.scroll_fps if mode == "now_playing" else settings.spectrum_fps
                if startup and identity is None:
                    await asyncio.sleep(frame_delay(frame_started, loop.time(), fps))
                    continue
                startup = False
                if mode != "now_playing":
                    tap = getattr(player, "spectrum", None)
                    levels = tap.levels() if tap else (0,) * 5
                    await native_call(output.show, (levels, title), artwork, loop.time() - started)
                else:
                    await native_call(output.show, title, artwork, loop.time() - started)
                await asyncio.sleep(frame_delay(frame_started, loop.time(), fps))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Stream Deck unavailable (%s); playback continues", type(exc).__name__)
    finally:
        if artwork_task:
            artwork_task.cancel()
            await asyncio.gather(artwork_task, return_exceptions=True)
        if output is not None:
            try:
                await native_call(output.close)
            except Exception as exc:
                log.warning("Stream Deck close failed (%s)", type(exc).__name__)
