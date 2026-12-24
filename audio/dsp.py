"""Optional DSP configuration and common PCM output stage."""

from dataclasses import dataclass, replace
import math
from pathlib import Path

import yaml

from .pcm import AlsaError, ExactFormatError


@dataclass(frozen=True)
class Band:
    type: str
    frequency_hz: float
    gain_db: float
    slope: float = 0.5
    q: float = 1.0


@dataclass(frozen=True)
class Profile:
    preamp_db: float
    filters: tuple[Band, ...]
    volume_adjustment_steps: int = 0


def number(value, low, high, label):
    n = float(value)
    if not math.isfinite(n) or not low <= n <= high:
        raise ValueError(f"{label} must be between {low} and {high}")
    return n


class DspSettings:
    def __init__(self, profiles, selected, enabled=False):
        self.profiles = profiles
        self.selected = selected
        self.enabled = enabled

    @property
    def active(self):
        return self.selected if self.enabled else None

    @property
    def active_volume_adjustment_steps(self):
        return self.profiles[self.selected].volume_adjustment_steps if self.enabled else 0


def load_dsp(path: Path):
    data = yaml.safe_load(path.read_text())
    profiles = {}
    for name, profile in data["profiles"].items():
        if not isinstance(name, str) or not name or name in ("on", "off", "toggle") or name != name.lower() or " " in name:
            raise ValueError("Use lowercase single-word profile names")
        bands = []
        for band in profile["filters"]:
            kind = band["type"]
            if kind not in ("low_shelf", "high_shelf", "peak"):
                raise ValueError(f"Unsupported DSP filter: {kind}")
            bands.append(Band(
                kind, number(band["frequency_hz"], 1, 96000, "frequency_hz"),
                number(band["gain_db"], -24, 24, "gain_db"),
                number(band.get("slope", .5), .01, 1, "slope"),
                number(band.get("q", 1), .01, 100, "q"),
            ))
        adjustment = profile.get("volume_adjustment_steps", 0)
        if type(adjustment) is not int or not -50 <= adjustment <= 50:
            raise ValueError("volume_adjustment_steps must be an integer between -50 and 50")
        profiles[name] = Profile(number(profile.get("preamp_db", 0), -60, 0, "preamp_db"), tuple(bands), adjustment)
    selected = data["profile"]
    if selected not in profiles or not isinstance(data.get("enabled", False), bool):
        raise ValueError("Select an existing DSP profile and a boolean enabled value")
    return DspSettings(profiles, selected, data.get("enabled", False))


class DspOutput:
    """Keep the hardware at S32_LE so DSP can toggle without reopening it."""

    def __init__(self, output, settings):
        self.output = output
        self.settings = settings
        self.format = None
        self.input_format = None
        self.stream = None
        self.initial = None

    def open(self, fmt):
        if fmt.bits_per_sample not in (16, 24, 32):
            raise ExactFormatError(f"Unsupported source bit depth: {fmt.bits_per_sample}")
        output_format = replace(fmt, bits_per_sample=32)
        self.output.open(output_format)
        self.input_format = fmt
        self.format = output_format
        self.initial = self.settings.active
        self.stream = None

    def write(self, data):
        if self.input_format is None:
            raise AlsaError("PCM is not open")
        width = self.input_format.bits_per_sample // 8
        if not data or len(data) % (width * self.input_format.channels):
            raise AlsaError("PCM write is not aligned to complete source frames")
        if width != 4:
            # Left-align signed PCM, padding only the least significant bits.
            # Byte slices avoid importing NumPy or doing floating-point work
            # in bypass. S32 input already has the correct alignment.
            padded = bytearray(len(data) // width * 4)
            for i in range(width):
                padded[4 - width + i::4] = data[i::width]
            data = bytes(padded)
        active = self.settings.active
        if active is not None or self.stream is not None:
            if self.stream is None:
                # Heavy numeric libraries are loaded only when DSP is used.
                from .eq import EqStream
                self.stream = EqStream(self.format, self.settings.profiles, self.initial)
            data = self.stream.process(data, active)
            if self.stream.bypassed:
                self.stream.clipping.flush()
                self.stream = None
        self.initial = None
        return self.output.write(data)

    def delay_frames(self):
        return self.output.delay_frames()

    def drain(self):
        self.output.drain()

    def drop(self):
        self.output.drop()

    def close(self):
        try:
            if self.stream is not None:
                self.stream.clipping.flush()
        finally:
            self.stream = self.format = self.input_format = self.initial = None
            self.output.close()
