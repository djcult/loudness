"""Optional Stream Deck endpoint. Observes PlayerController; never sends commands."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import math
import re
from pathlib import Path
from io import BytesIO
import logging
from control_model import Status

import aiohttp
import yaml

log = logging.getLogger("loudness.streamdeck")
MAX_ARTWORK_BYTES = 4_000_000
MAX_ARTWORK_PIXELS = 16_000_000
DEFAULT_FPS = 24
RECONNECT_SECONDS = 5.0
HEALTH_CHECK_SECONDS = 1.0
DISPLAY_MODES = ("now_playing", "spectrum_title", "spectrum", "spectrum_colour")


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
    volume_target: str = "auto"
    control_fade_seconds: float = 1.0
    spectrum_colours: tuple = ("#FF3030", "#FF9900", "#EEDD00", "#26DF70", "#329AFF")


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
        raise ValueError("display_mode must be " + ", ".join(DISPLAY_MODES))
    colours = data.get("spectrum_colours", defaults.spectrum_colours)
    if (not isinstance(colours, (list, tuple)) or len(colours) != 5
            or any(not isinstance(c, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in colours)):
        raise ValueError("spectrum_colours must contain five quoted #RRGGBB colours")
    volume_target = data.get("volume_target", defaults.volume_target)
    if volume_target not in ("auto", "qobuz", "amplifier", "none"):
        raise ValueError("volume_target must be auto, qobuz, amplifier or none")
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
        volume_target,
        number("control_fade_seconds", 1.0, 0, 10),
        tuple(colours),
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
        self.key_handler = None
        self.pressed_controls = set()
        self.control_opacity = {}
        self.playing = False
        self.volume_available = False

    def open(self):
        from StreamDeck.DeviceManager import DeviceManager
        from StreamDeck.ImageHelpers import PILHelper
        from StreamDeck.Transport.Transport import TransportError
        from now_playing import NowPlayingRenderer
        settings = self.settings
        decks = DeviceManager().enumerate()
        deck = next((d for d in decks if d.key_count() == 15
                     and d.key_layout() == (3, 5)), None)
        if deck is None:
            raise TransportError("No compatible 15-key Stream Deck")
        self.deck = deck
        deck.open()
        self.to_native = PILHelper.to_native_format
        self.key_size = deck.key_image_format()["size"]
        self.set_mode(settings.display_mode)
        deck.reset()
        deck.set_brightness(50)
        deck.set_key_callback(self._handle_key)

    def check_connection(self):
        # The SDK's reader can close the HID handle after a read error.
        # Check even when the display is static and sends no new images.
        from StreamDeck.Transport.Transport import TransportError
        if self.deck is None or not self.deck.is_open():
            raise TransportError("HID handle closed (possible reader failure)")
        if not self.deck.connected():
            raise TransportError("HID device no longer connected")

    def set_key_handler(self, handler):
        self.key_handler = handler

    def _handle_key(self, deck, key, state):
        handler = self.key_handler
        if handler is not None:
            handler(int(key), bool(state))

    def set_controls_state(self, pressed, playing, volume_available):
        self.pressed_controls = set(pressed)
        self.control_opacity = dict(pressed) if isinstance(pressed, dict) else {k: 1.0 for k in pressed}
        self.playing = bool(playing)
        self.volume_available = bool(volume_available)

    def _overlay_controls(self, tiles):
        if not self.pressed_controls:
            return tiles
        from PIL import Image, ImageDraw
        result = list(tiles)
        for key in self.pressed_controls:
            if key not in (0, 1, 2, 3, 4, 14) or (key in (3, 4) and not self.volume_available):
                continue
            tile = result[key].convert("RGBA")
            icon = Image.new("RGBA", tile.size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(icon)
            w, h = tile.size
            cx, cy = w // 2, h // 2
            white = (255, 255, 255, 190)
            shadow = (0, 0, 0, 145)
            def line(points, width):
                draw.line(points, fill=shadow, width=width + 3, joint="curve")
                draw.line(points, fill=white, width=width, joint="curve")
            if key == 0 and self.playing:
                line([(cx - 8, cy - 13), (cx - 8, cy + 13)], 7)
                line([(cx + 8, cy - 13), (cx + 8, cy + 13)], 7)
            elif key == 0:
                draw.polygon([(cx - 14, cy - 18), (cx - 14, cy + 14), (cx + 12, cy - 2)], fill=shadow)
                draw.polygon([(cx - 17, cy - 20), (cx - 17, cy + 12), (cx + 9, cy - 4)], fill=white)
            elif key in (1, 2):
                draw.polygon([(cx - 19, cy - 16), (cx - 19, cy + 12), (cx + 2, cy - 2)], fill=shadow)
                draw.polygon([(cx - 22, cy - 18), (cx - 22, cy + 10), (cx - 1, cy - 4)], fill=white)
                line([(cx + 11, cy - 15), (cx + 11, cy + 15)], 5)
            elif key == 14:
                # Display mode cycle: two curved arrows.
                for start, end in ((35, 190), (215, 370)):
                    draw.arc((cx - 15, cy - 15, cx + 15, cy + 15), start, end, fill=shadow, width=7)
                    draw.arc((cx - 15, cy - 15, cx + 15, cy + 15), start, end, fill=white, width=4)
                draw.polygon([(cx - 15, cy - 9), (cx - 22, cy + 1), (cx - 7, cy - 1)], fill=white)
                draw.polygon([(cx + 15, cy + 9), (cx + 22, cy - 1), (cx + 7, cy + 1)], fill=white)
            else:
                draw.polygon([(cx - 17, cy - 7), (cx - 8, cy - 7), (cx + 2, cy - 16),
                              (cx + 2, cy + 16), (cx - 8, cy + 7), (cx - 17, cy + 7)], fill=white)
                line([(cx + 9, cy), (cx + 19, cy)], 4)
                if key == 4:
                    line([(cx + 14, cy - 5), (cx + 14, cy + 5)], 4)
            if key == 1:
                icon = icon.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            opacity = self.control_opacity.get(key, 1.0)
            if opacity < 1.0:
                icon.putalpha(icon.getchannel("A").point(lambda a: round(a * opacity)))
            result[key] = Image.alpha_composite(tile, icon).convert("RGB")
        return result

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
            self.spectrum_renderer = ArtworkSpectrumRenderer(
                self.key_size, settings.spectrum_shading_percent,
                colours=settings.spectrum_colours if mode == "spectrum_colour" else None)
        self.previous_tiles = [None] * 15
        self._base_tiles = None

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

        if tiles is not None:
            self._base_tiles = tiles
        tiles = getattr(self, "_base_tiles", None)
        if tiles is not None:
            self._send_tiles(self._overlay_controls(tiles))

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
        deck, self.deck = self.deck, None
        self.key_handler = None
        if deck is not None:
            try:
                deck.set_key_callback(None)
                # The SDK reader uses nonblocking HID reads. Stop it before
                # closing so a reconnect does not leave a stale reader behind.
                deck.run_read_thread = False
                if deck.is_open():
                    deck.reset()
            finally:
                deck.close()


async def run_streamdeck(player, output=None, config_path=None):
    """Supervise the optional display without interrupting audio playback."""
    try:
        settings = load_streamdeck_settings(config_path)
        if hasattr(player, "set_volume_target"):
            player.set_volume_target(settings.volume_target)
    except Exception as exc:
        log.warning("Stream Deck configuration unavailable (%s); playback continues",
                    type(exc).__name__)
        return

    while True:
        # Production reconnects always enumerate again and get a fresh handle,
        # renderer and tile cache. An injected output is only used by tests.
        await _streamdeck_session(player, output if output is not None else DeckOutput(settings),
                                  settings)
        await asyncio.sleep(RECONNECT_SECONDS)


async def _streamdeck_session(player, output, settings):
    """Consume latest snapshots at a display cadence; audio never waits for USB."""
    artwork_task = None
    cache = OrderedDict()
    artwork = None
    art_url = None
    title = ""
    identity = None
    loop = asyncio.get_running_loop()
    started = loop.time()
    phase = "open"
    session_active = True
    try:
        pressed = set()
        released = {}
        pause_action = False
        def key_event(key, down):
            nonlocal pause_action
            if not session_active:
                return
            was_pressed = key in pressed
            if down:
                pressed.add(key)
                released.pop(key, None)
                if key == 0 and not was_pressed:
                    pause_action = player.get_state().active.status is Status.PLAYING
            else:
                pressed.discard(key)
                if was_pressed:
                    released[key] = loop.time()
            if down and not was_pressed and key in (0, 1, 2, 3, 4, 14):
                async def command(pause=pause_action):
                    if not session_active:
                        return
                    try:
                        if key == 0:
                            await (player.pause() if pause else player.play())
                        elif key == 1:
                            await player.previous()
                        elif key == 2:
                            await player.next()
                        elif key == 14:
                            player.display_mode = next_display_mode(getattr(player, "display_mode", None) or settings.display_mode)
                        elif key in (3, 4) and getattr(player, "volume_available", False):
                            await player.change_volume(-1 if key == 3 else 1)
                    except Exception as exc:
                        log.warning("Stream Deck control failed (%s)", type(exc).__name__)
                asyncio.create_task(command())
        if hasattr(output, "set_key_handler"):
            output.set_key_handler(lambda key, down: loop.call_soon_threadsafe(key_event, key, down))
        mode = settings.display_mode
        fps = settings.scroll_fps if mode == "now_playing" else settings.spectrum_fps
        await native_call(output.open)
        requested = getattr(player, "display_mode", None) or settings.display_mode
        if requested != mode:
            phase = "set mode"
            await native_call(output.set_mode, requested)
            mode = requested
            fps = settings.scroll_fps if mode == "now_playing" else settings.spectrum_fps
        startup = hasattr(output, "show_startup")
        if startup:
            phase = "startup image"
            await native_call(output.show_startup)
        log.info("Stream Deck display and controls ready (target %.1f FPS)",
                 fps)
        timeout = aiohttp.ClientTimeout(total=8)
        phase = "subscribe"
        async with aiohttp.ClientSession(timeout=timeout) as http, player.subscribe() as events:
            next_health_check = loop.time() + HEALTH_CHECK_SECONDS
            while True:
                frame_started = loop.time()
                if frame_started >= next_health_check and hasattr(output, "check_connection"):
                    phase = "health check"
                    await native_call(output.check_connection)
                    next_health_check = loop.time() + HEALTH_CHECK_SECONDS
                phase = "state update"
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
                    phase = "set mode"
                    await native_call(output.set_mode, requested)
                    mode = requested
                    started = loop.time()
                fps = settings.scroll_fps if mode == "now_playing" else settings.spectrum_fps
                if startup and identity is None:
                    await asyncio.sleep(frame_delay(frame_started, loop.time(), fps))
                    continue
                startup = False
                if hasattr(output, "set_controls_state"):
                    visible = {key: 1.0 for key in pressed}
                    for key, released_at in list(released.items()):
                        fade = settings.control_fade_seconds
                        opacity = 1.0 - (frame_started - released_at) / fade if fade else 0.0
                        if opacity > 0:
                            visible[key] = min(1.0, opacity)
                        else:
                            released.pop(key, None)
                    output.set_controls_state(visible, pause_action,
                                              getattr(player, "volume_available", False))
                phase = "render/write"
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
        # HID errors contain useful transport diagnostics; other exceptions
        # may contain sensitive artwork URLs, so log only their class.
        detail = (": " + str(exc).replace("\n", " ")[:240]
                  if type(exc).__name__ == "TransportError" else "")
        log.warning("Stream Deck unavailable (%s%s) during %s; playback continues; retrying in %g seconds",
                    type(exc).__name__, detail, phase, RECONNECT_SECONDS)
    finally:
        session_active = False
        if artwork_task:
            artwork_task.cancel()
            await asyncio.gather(artwork_task, return_exceptions=True)
        if output is not None:
            try:
                await native_call(output.close)
            except Exception as exc:
                log.warning("Stream Deck close failed (%s)", type(exc).__name__)
