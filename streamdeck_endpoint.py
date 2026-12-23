"""Optional Stream Deck endpoint. Observes PlayerController; never sends commands."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import math
from pathlib import Path
from io import BytesIO
import logging

import aiohttp
import yaml

log = logging.getLogger("loudness.streamdeck")
MAX_ARTWORK_BYTES = 4_000_000
MAX_ARTWORK_PIXELS = 16_000_000
FPS = 12


@dataclass(frozen=True)
class StreamDeckSettings:
    scroll_start_hold_seconds: float = 2.5
    scroll_end_hold_seconds: float = 3.0


def load_streamdeck_settings(path=None):
    defaults = StreamDeckSettings()
    if path is None:
        return defaults
    with Path(path).open() as file:
        data = yaml.safe_load(file)
    if not isinstance(data, dict):
        raise ValueError("Stream Deck configuration must be a mapping")

    def seconds(name, default):
        value = data.get(name, default)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0 <= value <= 60):
            raise ValueError(f"{name} must be a number between 0 and 60")
        return float(value)

    return StreamDeckSettings(
        seconds("scroll_start_hold_seconds", defaults.scroll_start_hold_seconds),
        seconds("scroll_end_hold_seconds", defaults.scroll_end_hold_seconds),
    )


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
    def __init__(self, config_path=None):
        self.config_path = config_path
        self.deck = None
        self.previous = [None] * 15
        self.renderer = None

    def open(self):
        from StreamDeck.DeviceManager import DeviceManager
        from StreamDeck.ImageHelpers import PILHelper
        from now_playing import NowPlayingRenderer
        settings = load_streamdeck_settings(self.config_path)
        decks = DeviceManager().enumerate()
        deck = next((d for d in decks if d.key_count() == 15
                     and d.key_layout() == (3, 5)), None)
        if deck is None:
            raise RuntimeError("No compatible 15-key Stream Deck")
        deck.open()
        self.deck = deck
        self.to_native = PILHelper.to_native_format
        self.renderer = NowPlayingRenderer(
            deck.key_image_format()["size"],
            start_hold=settings.scroll_start_hold_seconds,
            end_hold=settings.scroll_end_hold_seconds)
        deck.reset()
        deck.set_brightness(50)

    def show(self, title, artwork, elapsed):
        tiles = self.renderer.render(title, artwork, elapsed)
        if tiles is None:
            return
        for i, tile in enumerate(tiles):
            # Compare pixels before encoding; unchanged rows need no USB writes.
            pixels = tile.tobytes()
            if pixels != self.previous[i]:
                self.deck.set_key_image(i, self.to_native(self.deck, tile))
                self.previous[i] = pixels

    def close(self):
        if self.deck is not None:
            try:
                self.deck.reset()
            finally:
                self.deck.close()
                self.deck = None


async def run_streamdeck(player, output=None, config_path=None):
    """Consume latest snapshots at a display cadence; audio never waits for USB."""
    output = output if output is not None else DeckOutput(config_path)
    artwork_task = None
    cache = OrderedDict()
    artwork = None
    art_url = None
    title = ""
    identity = None
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        await native_call(output.open)
        log.info("Stream Deck now playing display ready (display only)")
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as http, player.subscribe() as events:
            while True:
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
                await native_call(output.show, title, artwork, loop.time() - started)
                await asyncio.sleep(1 / FPS)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Stream Deck unavailable (%s); playback continues", type(exc).__name__)
    finally:
        if artwork_task:
            artwork_task.cancel()
            await asyncio.gather(artwork_task, return_exceptions=True)
        try:
            await native_call(output.close)
        except Exception as exc:
            log.warning("Stream Deck close failed (%s)", type(exc).__name__)
