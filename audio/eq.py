"""Integer PCM EQ using stateful SOS filters. Loaded on demand."""

import logging
import math
import time

import numpy as np
from scipy.signal import sosfilt


def coefficients(band, rate):
    # RBJ audio EQ cookbook biquads.
    if not 0 < band.frequency_hz < rate / 2:
        raise ValueError("DSP filter frequency must be below Nyquist")
    a = 10 ** (band.gain_db / 40)
    omega = 2 * math.pi * band.frequency_hz / rate
    c, s = math.cos(omega), math.sin(omega)
    if band.type == "peak":
        alpha = s / (2 * band.q)
        b0, b1, b2 = 1 + alpha * a, -2 * c, 1 - alpha * a
        a0, a1, a2 = 1 + alpha / a, -2 * c, 1 - alpha / a
    else:
        alpha = s / 2 * math.sqrt((a + 1 / a) * (1 / band.slope - 1) + 2)
        beta = 2 * math.sqrt(a) * alpha
        if band.type == "low_shelf":
            b0 = a * ((a + 1) - (a - 1) * c + beta)
            b1 = 2 * a * ((a - 1) - (a + 1) * c)
            b2 = a * ((a + 1) - (a - 1) * c - beta)
            a0 = (a + 1) + (a - 1) * c + beta
            a1 = -2 * ((a - 1) + (a + 1) * c)
            a2 = (a + 1) + (a - 1) * c - beta
        else:
            b0 = a * ((a + 1) + (a - 1) * c + beta)
            b1 = -2 * a * ((a - 1) + (a + 1) * c)
            b2 = a * ((a + 1) + (a - 1) * c - beta)
            a0 = (a + 1) - (a - 1) * c + beta
            a1 = 2 * ((a - 1) - (a + 1) * c)
            a2 = (a + 1) - (a - 1) * c - beta
    return [b0 / a0, b1 / a0, b2 / a0, 1., a1 / a0, a2 / a0]


def decode(data, fmt):
    bits = fmt.bits_per_sample
    if bits == 24:
        packed = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        values = packed[:, 0] | (packed[:, 1] << 8) | (packed[:, 2] << 16)
        values = (values ^ 0x800000) - 0x800000
    else:
        values = np.frombuffer(data, dtype="<i2" if bits == 16 else "<i4")
    return values.astype(np.float64).reshape(-1, fmt.channels)


def encode(samples, bits, monitor=None):
    limit = 1 << (bits - 1)
    rounded = np.rint(samples)
    if monitor is not None:
        monitor.observe(rounded, limit)
    values = np.clip(rounded, -limit, limit - 1)
    if bits == 24:
        integers = values.astype(np.int32).ravel()
        packed = np.empty((integers.size, 3), dtype=np.uint8)
        for i in range(3):
            packed[:, i] = (integers >> (8 * i)) & 0xff
        return packed.tobytes()
    return values.astype("<i2" if bits == 16 else "<i4").tobytes()


class ClippingMonitor:
    """Count sample saturations before quantization, not full-scale source PCM."""

    def __init__(self, fmt, profile, interval=5.0):
        self.fmt = fmt
        self.profile = profile
        self.interval = interval
        self.last_report = None
        self.count = 0
        self.peak = 0.

    def observe(self, rounded, limit):
        # Fast extrema check first; only allocate comparison masks on overflow.
        low, high = float(rounded.min()), float(rounded.max())
        if low < -limit or high > limit - 1:
            self.count += int(np.count_nonzero((rounded < -limit) | (rounded > limit - 1)))
            self.peak = max(self.peak, abs(low) / limit, abs(high) / limit)
        if self.count and (self.last_report is None or
                           time.monotonic() - self.last_report >= self.interval):
            self.flush()

    def flush(self):
        if not self.count:
            return
        logging.getLogger("audio.eq").warning(
            "DSP clipping: profile=%s rate=%d Hz clipped_samples=%d peak=%+.3f dBFS",
            self.profile or "off (fade)", self.fmt.sample_rate, self.count,
            20 * math.log10(self.peak))
        self.last_report = time.monotonic()
        self.count = 0
        self.peak = 0.

    def select(self, profile):
        self.flush()
        self.profile = profile
        self.last_report = None


class ChannelFilter:
    """Stateful mono SOS chain and gain; samples never cross channels."""

    def __init__(self, rate, channel):
        self.gain = 10 ** (channel.gain_db / 20)
        self.sos = np.array([coefficients(b, rate) for b in channel.filters])
        self.zi = np.zeros((len(self.sos), 2))

    def process(self, samples):
        wet = samples * self.gain if self.gain != 1. else samples
        if len(self.sos):
            wet, self.zi = sosfilt(self.sos, wet, zi=self.zi)
        return wet


class Filter:
    def __init__(self, fmt, profile):
        self.preamp = 10 ** (profile.preamp_db / 20)
        self.sos = np.array([coefficients(b, fmt.sample_rate) for b in profile.filters])
        self.zi = np.zeros((len(self.sos), 2, fmt.channels))
        self.channels = {}
        if fmt.channels == 2:
            for index, channel in enumerate((profile.left, profile.right)):
                if channel.filters or channel.gain_db:
                    self.channels[index] = ChannelFilter(fmt.sample_rate, channel)
        elif any(c.filters or c.gain_db for c in (profile.left, profile.right)):
            logging.getLogger("audio.eq").warning(
                "Stereo DSP channel correction skipped for %d-channel PCM", fmt.channels)

    def process(self, dry):
        wet = dry * self.preamp
        if len(self.sos):
            wet, self.zi = sosfilt(self.sos, wet, axis=0, zi=self.zi)
        for index, channel in self.channels.items():
            wet[:, index] = channel.process(wet[:, index])
        return wet


class EqStream:
    """Maintain filter history across chunks and fade between profiles in 20 ms."""

    def __init__(self, fmt, profiles, initial):
        self.fmt = fmt
        self.profiles = profiles
        self.filters = {}
        self.weights = {initial: 1.}
        self.start = self.weights
        self.target = initial
        self.fade_frames = max(1, fmt.sample_rate // 50)
        self.elapsed = self.fade_frames
        self.clipping = ClippingMonitor(fmt, initial)

    @property
    def bypassed(self):
        return self.target is None and self.elapsed == self.fade_frames

    def process(self, data, target):
        if target != self.target:
            self.clipping.select(target)
            self.start = self.weights.copy()
            self.target = target
            self.elapsed = 0
        if self.bypassed:
            return data
        if self.elapsed == self.fade_frames:
            if target not in self.filters:
                self.filters[target] = Filter(self.fmt, self.profiles[target])
            return encode(self.filters[target].process(decode(data, self.fmt)),
                          self.fmt.bits_per_sample, self.clipping)
        frame_bytes = self.fmt.channels * (self.fmt.bits_per_sample // 8)
        frames = len(data) // frame_bytes
        if target is None:
            frames = min(frames, self.fade_frames - self.elapsed)
        if not frames:
            return data
        count = frames * frame_bytes
        dry = decode(data[:count], self.fmt)
        alpha = np.minimum(1., (self.elapsed + np.arange(1, frames + 1)) / self.fade_frames)
        result = np.zeros_like(dry)
        keys = self.start.keys() | {target}
        for name in keys:
            weights = self.start.get(name, 0.) * (1 - alpha) + (alpha if name == target else 0.)
            if not np.any(weights):
                continue
            if name is None:
                samples = dry
            else:
                if name not in self.filters:
                    self.filters[name] = Filter(self.fmt, self.profiles[name])
                samples = self.filters[name].process(dry)
            result += samples * weights[:, None]
        self.elapsed = min(self.fade_frames, self.elapsed + frames)
        last = float(alpha[-1])
        self.weights = {name: self.start.get(name, 0.) * (1 - last) + (last if name == target else 0.)
                        for name in keys}
        if self.elapsed == self.fade_frames:
            self.start = self.weights = {target: 1.}
            self.filters = {name: f for name, f in self.filters.items() if name == target}
        return encode(result, self.fmt.bits_per_sample, self.clipping) + data[count:]
