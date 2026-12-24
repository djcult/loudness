"""Experimental read-only PCM observer and artwork spectrum renderer."""
import math
import time
import threading
from collections import deque
import logging

import numpy as np
from PIL import Image, ImageOps
from now_playing import canvas_size, slice_tiles

log = logging.getLogger(__name__)
EDGES = (20, 80, 320, 1280, 5120, 20000)


def band_levels(samples, rate, floor=-60, ceiling=-12):
    # Stereo power, not mono sum (which would cancel antiphase content).
    window = np.hanning(len(samples))
    power = abs(np.fft.rfft(samples * window[:, None], axis=0)) ** 2
    power = power.mean(axis=1) * 2 / (len(samples) * np.sum(window ** 2))
    frequencies = np.fft.rfftfreq(len(samples), 1 / rate)
    db = [10 * np.log10(max(1e-20, power[(frequencies >= lo) &
          (frequencies < hi)].sum())) for lo, hi in zip(EDGES, EDGES[1:])]
    return np.clip((np.array(db) - floor) / (ceiling - floor), 0, 1)


class SpectrumTap:
    """Wrap S32 output. Publish immutable PCM blocks; worker owns all FFT work."""
    def __init__(self, output, settings):
        self.output, self.settings = output, settings
        self.pending = deque(maxlen=16)
        self.frames = deque(maxlen=200)
        self.generation = 0
        self.format = None
        self.worker = None
        self.stop_event = None
        self.last = (0.,) * 5

    def open(self, fmt):
        self.close()
        self.output.open(fmt)
        self.format = fmt
        self.generation += 1
        self.pending.clear()
        self.frames.clear()
        self.last = (0.,) * 5
        self.stop_event = threading.Event()
        self.worker = threading.Thread(target=self._analyse,
            args=(fmt, self.stop_event, self.generation), daemon=True)
        self.worker.start()

    def write(self, data):
        count = self.output.write(data)
        if self.format and self.format.bits_per_sample == 32:
            try:
                delay = self.output.delay_frames() or 0
                end = time.monotonic() + delay / self.format.sample_rate
                self.pending.append((data, end))
            except Exception:
                pass
        return count

    def _analyse(self, fmt, stop, generation):
        rate = fmt.sample_rate
        hop = max(1, rate // 100)
        size = max(hop, rate // 10)
        buf = np.empty((0, fmt.channels))
        smooth = np.zeros(5)
        last_end = None
        try:
            while not stop.is_set():
                try:
                    data, end = self.pending.popleft()
                except IndexError:
                    stop.wait(.003)
                    continue
                x = np.frombuffer(data, dtype="<i4").reshape(-1, fmt.channels)
                x = x.astype(np.float64) / 2147483648
                start = end - len(x) / rate
                if last_end is not None and abs(start - last_end) > .15:
                    buf = np.empty((0, fmt.channels))
                    smooth[:] = 0
                last_end = end
                buf = np.concatenate((buf, x))
                while len(buf) >= size and not stop.is_set():
                    target = band_levels(buf[:size], rate, self.settings.spectrum_floor_db,
                                         self.settings.spectrum_ceiling_db)
                    tau = np.where(target > smooth, self.settings.spectrum_attack_ms,
                                   self.settings.spectrum_decay_ms) / 1000
                    smooth += (target - smooth) * (1 - np.exp(-hop / rate / tau))
                    timestamp = end - (len(buf) - size / 2) / rate
                    if generation == self.generation:
                        self.frames.append((timestamp, tuple(smooth)))
                    buf = buf[hop:]
        except Exception:
            log.exception("Spectrum analysis stopped; playback continues")

    def levels(self):
        now = time.monotonic()
        while self.frames and self.frames[0][0] <= now:
            try:
                self.last_time, self.last = self.frames.popleft()
            except IndexError:
                break
        age = now - getattr(self, "last_time", 0)
        decay = math.exp(-max(0, age - .03) / (self.settings.spectrum_decay_ms / 1000))
        return tuple(v * decay for v in self.last)

    def delay_frames(self):
        return self.output.delay_frames()

    def drain(self):
        self.output.drain()

    def drop(self):
        self.output.drop()
        self.frames.clear()
        self.last = (0.,) * 5

    def close(self):
        if self.stop_event:
            self.stop_event.set()
        if self.worker:
            self.worker.join(timeout=.2)
        self.worker = None
        self.generation += 1
        self.format = None
        self.pending.clear()
        self.frames.clear()
        self.last = (0.,) * 5
        self.output.close()


class ArtworkSpectrumRenderer:
    def __init__(self, key_size, shading=80, colours=None):
        self.colours = colours
        self.key_size = key_size
        self.shading = shading / 100
        self.artwork = None
        self.original = None
        self.previous = None
        self.tiles = None

    def render(self, levels, artwork, elapsed=0):
        if self.colours is not None:
            artwork = None
        if self.original is None or artwork is not self.artwork:
            self.artwork = artwork
            size = canvas_size(self.key_size)
            canvas = (ImageOps.fit(artwork.convert("RGB"), size, Image.Resampling.LANCZOS)
                      if artwork is not None else Image.new("RGB", size, "#101010"))
            self.original = (tuple(Image.new("RGB", self.key_size, self.colours[i % 5])
                                   for i in range(15)) if self.colours is not None
                             else slice_tiles(canvas, self.key_size))
            self.black = Image.new("RGB", self.key_size)
            self.previous = [-1] * 15
            self.tiles = list(self.original)
        changed = False
        for i, original in enumerate(self.original):
            row, col = divmod(i, 5)
            level = max(0., min(1., 3 * levels[col] - (2 - row)))
            shade = round(255 * self.shading * (1 - level))
            if shade != self.previous[i]:
                self.tiles[i] = Image.blend(original, self.black, shade / 255)
                self.previous[i] = shade
                changed = True
        return list(self.tiles) if changed else None
