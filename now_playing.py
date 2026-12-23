"""Display-only, source-independent now playing presentation."""

from PIL import Image, ImageDraw, ImageFont, ImageOps

COLUMNS, ROWS, GAP = 5, 3, 30
FONT = "DejaVuSans-Bold.ttf"
HOLD_SECONDS = 2.5
SCROLL_SPEED = 48.0  # visible pixels per second


def canvas_size(key_size, gap=GAP):
    w, h = key_size
    return COLUMNS * w + (COLUMNS - 1) * gap, ROWS * h + (ROWS - 1) * gap


def slice_tiles(canvas, key_size, gap=GAP):
    w, h = key_size
    return [canvas.crop((col * (w + gap), row * (h + gap),
                         col * (w + gap) + w, row * (h + gap) + h))
            for row in range(ROWS) for col in range(COLUMNS)]


def marquee_offset(overflow, elapsed, speed=SCROLL_SPEED, hold=HOLD_SECONDS):
    if overflow <= 0:
        return 0
    travel = overflow / speed
    phase = max(0, elapsed) % (2 * hold + travel)
    return min(overflow, max(0, int((phase - hold) * speed)))


class NowPlayingRenderer:
    """Build a gap-aware cover mosaic and a continuous bottom-row title."""

    def __init__(self, key_size, gap=GAP):
        self.key_size = key_size
        self.gap = gap
        w, h = key_size
        self.width = COLUMNS * w
        self.height = h
        self.padding = max(2, w // 10)
        self.font = ImageFont.truetype(FONT, max(8, round(h * .66)))
        self._cover = None
        self._tiles = None
        self._title = None
        self._text = None
        self._last = None

    def _background(self, artwork):
        size = canvas_size(self.key_size, self.gap)
        canvas = (ImageOps.fit(artwork.convert("RGB"), size, Image.Resampling.LANCZOS)
                  if artwork is not None else Image.new("RGB", size, "#101010"))
        return slice_tiles(canvas, self.key_size, self.gap)

    def _title_mask(self, title):
        if not title:
            return None
        bbox = self.font.getbbox(title)
        width = max(1, bbox[2] - bbox[0])
        height = max(1, bbox[3] - bbox[1])
        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).text((-bbox[0], -bbox[1]), title, fill=255, font=self.font)
        return mask

    def render(self, title, artwork, elapsed):
        """Return new tiles or None if the visible frame is unchanged."""
        title = " ".join(title.upper().split())[:1024]
        if self._tiles is None or self._cover is not artwork:
            self._cover = artwork
            self._tiles = self._background(artwork)
            self._last = None
        if title != self._title:
            self._title = title
            self._text = self._title_mask(title)
            self._last = None
        mask = self._text
        viewport = self.width - 2 * self.padding
        overflow = max(0, mask.width - viewport) if mask else 0
        offset = marquee_offset(overflow, elapsed)
        if self._last == offset:
            return None
        self._last = offset
        tiles = list(self._tiles)
        if mask is None:
            return tiles

        # Compose the text over the five visible LCDs, not over dead gaps.
        # No glyph pixels disappear permanently behind the physical bezels.
        w, h = self.key_size
        strip = Image.new("RGB", (self.width, h))
        for col, tile in enumerate(tiles[-COLUMNS:]):
            strip.paste(tile, (col * w, 0))
        dimmed = Image.blend(strip, Image.new("RGB", strip.size), .65)
        x = self.padding - offset if overflow else (self.width - mask.width) // 2
        y = (h - mask.height) // 2
        dimmed.paste((255, 255, 255), (x, y, x + mask.width, y + mask.height), mask)
        for col in range(COLUMNS):
            tiles[-COLUMNS + col] = dimmed.crop((col * w, 0, (col + 1) * w, h))
        return tiles
