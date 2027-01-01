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
class Channel:
    gain_db: float = 0.0
    filters: tuple[Band, ...] = ()


@dataclass(frozen=True)
class Profile:
    preamp_db: float
    filters: tuple[Band, ...]
    volume_adjustment_steps: int = 0
    left: Channel = Channel()
    right: Channel = Channel()


def combine_profiles(room: Profile, loudness: Profile) -> Profile:
    """Compose both profiles in float64, with a single final quantization."""
    def combine_channel(a: Channel, b: Channel) -> Channel:
        return Channel(a.gain_db + b.gain_db, a.filters + b.filters)

    return Profile(
        room.preamp_db + loudness.preamp_db,
        room.filters + loudness.filters,
        room.volume_adjustment_steps + loudness.volume_adjustment_steps,
        combine_channel(room.left, loudness.left),
        combine_channel(room.right, loudness.right),
    )


ROOM_LOUDNESS = "room+loudness"
COMPONENTS = ("room", "loudness")


def number(value, low, high, label):
    n = float(value)
    if not math.isfinite(n) or not low <= n <= high:
        raise ValueError(f"{label} must be between {low} and {high}")
    return n


class DspSettings:
    def __init__(self, profiles, selected, enabled=False):
        self.profiles = dict(profiles)
        if all(name in self.profiles for name in COMPONENTS):
            if ROOM_LOUDNESS in self.profiles:
                raise ValueError(f"{ROOM_LOUDNESS} is derived from room and loudness")
            self.profiles[ROOM_LOUDNESS] = combine_profiles(
                self.profiles["room"], self.profiles["loudness"])
        self.selected = selected
        self.enabled = enabled

    @property
    def active(self):
        return self.selected if self.enabled else None

    @property
    def active_volume_adjustment_steps(self):
        return self.profiles[self.selected].volume_adjustment_steps if self.enabled else 0

    def component_selection(self, component, enabled):
        """Resolve an independent room/loudness toggle to the existing profile API."""
        if component not in COMPONENTS or component not in self.profiles:
            raise ValueError(f"DSP component unavailable: {component}")
        active = set(COMPONENTS) if self.active == ROOM_LOUDNESS and all(
            name in self.profiles for name in COMPONENTS) else {self.active}
        if enabled:
            active.add(component)
            if all(name in active for name in COMPONENTS):
                return ROOM_LOUDNESS, True
            return component, True
        if component not in active:
            return self.selected, self.enabled
        active.remove(component)
        if active:
            return active.pop(), True
        return self.selected, False


def load_bands(filters):
    bands = []
    for band in filters:
        kind = band["type"]
        if kind not in ("low_shelf", "high_shelf", "peak"):
            raise ValueError(f"Unsupported DSP filter: {kind}")
        bands.append(Band(
            kind, number(band["frequency_hz"], 1, 96000, "frequency_hz"),
            number(band["gain_db"], -24, 24, "gain_db"),
            number(band.get("slope", .5), .01, 1, "slope"),
            number(band.get("q", 1), .01, 100, "q"),
        ))
    return tuple(bands)


def load_channel(profile, name):
    channel = profile.get(name, {})
    if not isinstance(channel, dict):
        raise ValueError(f"DSP {name} channel must be a mapping")
    return Channel(number(channel.get("gain_db", 0), -24, 24, f"{name}.gain_db"),
                   load_bands(channel.get("filters", ())))


def load_dsp(path: Path):
    data = yaml.safe_load(path.read_text())
    profiles = {}
    for name, profile in data["profiles"].items():
        if not isinstance(name, str) or not name or name in ("on", "off", "toggle") or name != name.lower() or " " in name:
            raise ValueError("Use lowercase single-word profile names")
        adjustment = profile.get("volume_adjustment_steps", 0)
        if type(adjustment) is not int or not -50 <= adjustment <= 50:
            raise ValueError("volume_adjustment_steps must be an integer between -50 and 50")
        profiles[name] = Profile(
            number(profile.get("preamp_db", 0), -60, 0, "preamp_db"),
            load_bands(profile.get("filters", ())), adjustment,
            load_channel(profile, "left"), load_channel(profile, "right"),
        )
    settings = DspSettings(profiles, data["profile"], data.get("enabled", False))
    if settings.selected not in settings.profiles or not isinstance(settings.enabled, bool):
        raise ValueError("Select an existing DSP profile and a boolean enabled value")
    return settings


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
