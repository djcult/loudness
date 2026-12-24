"""Display-only, source-independent now playing presentation."""

import logging
import unicodedata

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps, ImageFilter

COLUMNS, ROWS, GAP = 5, 3, 30
FONT = "DejaVuSans-Bold.ttf"
CJK_FONT = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
log = logging.getLogger("loudness.streamdeck")
START_HOLD_SECONDS = 2.5
END_HOLD_SECONDS = 3.0
SCROLL_SPEED = 48.0  # virtual canvas pixels per second
TRACK_TEXT_COLOUR = "#666666"


def canvas_size(key_size, gap=GAP):
    w, h = key_size
    return COLUMNS * w + (COLUMNS - 1) * gap, ROWS * h + (ROWS - 1) * gap


def slice_tiles(canvas, key_size, gap=GAP):
    w, h = key_size
    return [canvas.crop((col * (w + gap), row * (h + gap),
                         col * (w + gap) + w, row * (h + gap) + h))
            for row in range(ROWS) for col in range(COLUMNS)]


def marquee_offset(overflow, elapsed, speed=SCROLL_SPEED,
                   start_hold=START_HOLD_SECONDS, end_hold=END_HOLD_SECONDS):
    if overflow <= 0:
        return 0
    travel = overflow / speed
    phase = max(0, elapsed) % (start_hold + travel + end_hold)
    return min(overflow, max(0, int((phase - start_hold) * speed)))


def needs_cjk_font(title):
    # Use the Japanese face of Noto Sans CJK for Japanese/mixed-script titles.
    # Includes ideographs, kana, hangul and full/halfwidth CJK forms.
    return any(any(marker in unicodedata.name(char, "") for marker in
                   ("CJK", "HIRAGANA", "KATAKANA", "HANGUL"))
               for char in title)


class NowPlayingRenderer:
    """Build a gap-aware cover mosaic and a continuous bottom-row title."""

    def __init__(self, key_size, gap=GAP, start_hold=START_HOLD_SECONDS,
                 end_hold=END_HOLD_SECONDS, speed=SCROLL_SPEED,
                 text_colour=TRACK_TEXT_COLOUR, outline_colour="#000000", outline_width=2,
                 background_shading_percent=65):
        self.key_size = key_size
        self.gap = gap
        self.start_hold = start_hold
        self.end_hold = end_hold
        self.speed = speed
        self.text_colour = ImageColor.getrgb(text_colour)
        w, h = key_size
        self.width = canvas_size(key_size, gap)[0]
        self.height = h
        self.padding = max(2, w // 10)
        self.font_size = max(8, round(h * .66))
        self.background_shading = background_shading_percent / 100
        self.outline_width = outline_width
        self.outline_colour = ImageColor.getrgb(outline_colour)
        self.font = ImageFont.truetype(FONT, self.font_size)
        self._cjk_font = None
        self._cjk_checked = False
        self._cover = None
        self._tiles = None
        self._strip = None
        self._title = None
        self._text = None
        self._outline = None
        self._last = None

    def _background(self, artwork):
        size = canvas_size(self.key_size, self.gap)
        canvas = (ImageOps.fit(artwork.convert("RGB"), size, Image.Resampling.LANCZOS)
                  if artwork is not None else Image.new("RGB", size, "#101010"))
        return canvas

    def _font_for(self, title):
        if not needs_cjk_font(title):
            return self.font
        if not self._cjk_checked:
            self._cjk_checked = True
            try:
                self._cjk_font = ImageFont.truetype(CJK_FONT, self.font_size, index=0)
            except OSError:
                log.warning("Japanese/CJK font unavailable; install fonts-noto-cjk")
        return self._cjk_font or self.font

    def _title_mask(self, title):
        if not title:
            return None
        font = self._font_for(title)
        # Reserve space for the outline when centring or scrolling the title.
        bbox = font.getbbox(title, stroke_width=self.outline_width)
        width = max(1, bbox[2] - bbox[0])
        height = max(1, bbox[3] - bbox[1])
        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).text((-bbox[0], -bbox[1]), title, fill=255, font=font)
        return mask

    def overlay_title(self, title, tiles, elapsed):
        """Draw the same marquee over the current animated bottom row."""
        title = " ".join(title.upper().split())[:1024]
        if title != self._title:
            self._title = title
            self._text = self._title_mask(title)
            self._outline = (self._text.filter(ImageFilter.MaxFilter(2 * self.outline_width + 1))
                             if self._text is not None and self.outline_width else None)
        mask = self._text
        if mask is None:
            return tiles
        w, h = self.key_size
        strip = Image.new("RGB", (self.width, h))
        for col in range(COLUMNS):
            strip.paste(tiles[-COLUMNS + col], (col * (w + self.gap), 0))
        overflow = max(0, mask.width - (self.width - 2 * self.padding))
        offset = marquee_offset(overflow, elapsed, speed=self.speed,
                                start_hold=self.start_hold, end_hold=self.end_hold)
        x = self.padding - offset if overflow else (self.width - mask.width) // 2
        y = (h - mask.height) // 2
        bounds = (x, y, x + mask.width, y + mask.height)
        if self._outline is not None:
            strip.paste(self.outline_colour, bounds, self._outline)
        strip.paste(self.text_colour, bounds, mask)
        for col in range(COLUMNS):
            left = col * (w + self.gap)
            tiles[-COLUMNS + col] = strip.crop((left, 0, left + w, h))
        return tiles

    def render(self, title, artwork, elapsed):
        """Return new tiles or None if the visible frame is unchanged."""
        title = " ".join(title.upper().split())[:1024]
        if self._tiles is None or self._cover is not artwork:
            self._cover = artwork
            canvas = self._background(artwork)
            strip_top = canvas.height - self.height
            self._strip = canvas.crop((0, strip_top, self.width, canvas.height))
            if artwork is not None:
                upper = canvas.crop((0, 0, self.width, strip_top))
                canvas.paste(Image.blend(upper, Image.new("RGB", upper.size), self.background_shading), (0, 0))
            self._tiles = slice_tiles(canvas, self.key_size, self.gap)
            self._last = None
        if title != self._title:
            self._title = title
            self._text = self._title_mask(title)
            self._outline = (self._text.filter(ImageFilter.MaxFilter(2 * self.outline_width + 1))
                             if self._text is not None and self.outline_width else None)
            self._last = None
        mask = self._text
        viewport = self.width - 2 * self.padding
        overflow = max(0, mask.width - viewport) if mask else 0
        offset = marquee_offset(overflow, elapsed, speed=self.speed, start_hold=self.start_hold,
                                end_hold=self.end_hold)
        if self._last == offset:
            return None
        self._last = offset
        tiles = list(self._tiles)
        if mask is None:
            return tiles

        # The title uses exactly the same virtual X coordinates as artwork.
        # Pixels corresponding to the physical bezels are omitted on slicing.
        w, h = self.key_size
        label_strip = self._strip.copy()
        x = self.padding - offset if overflow else (self.width - mask.width) // 2
        y = (h - mask.height) // 2
        bounds = (x, y, x + mask.width, y + mask.height)
        if self._outline is not None:
            label_strip.paste(self.outline_colour, bounds, self._outline)
        label_strip.paste(self.text_colour, bounds, mask)
        for col in range(COLUMNS):
            tiles[-COLUMNS + col] = label_strip.crop((col * (w + self.gap), 0, col * (w + self.gap) + w, h))
        return tiles
