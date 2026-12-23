"""Optional DSP configuration and common PCM output stage."""

from dataclasses import dataclass
import math
from pathlib import Path

import yaml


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

    def command(self, line):
        value = line.removeprefix("dsp").strip()
        if value == "on":
            self.enabled = True
        elif value == "off":
            self.enabled = False
        elif value == "toggle":
            self.enabled = not self.enabled
        elif value in self.profiles:
            self.selected = value
            self.enabled = True
        elif value:
            print("Use dsp on, off, toggle or a profile name.")
        print(f"DSP: {self.active or 'off (bit-perfect bypass)'} · profiles: {', '.join(self.profiles)}")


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
        profiles[name] = Profile(number(profile.get("preamp_db", 0), -60, 0, "preamp_db"), tuple(bands))
    selected = data["profile"]
    if selected not in profiles or not isinstance(data.get("enabled", False), bool):
        raise ValueError("Select an existing DSP profile and a boolean enabled value")
    return DspSettings(profiles, selected, data.get("enabled", False))


class DspOutput:
    """Decorate the PCM output. Disabled writes forward the same bytes object."""

    def __init__(self, output, settings):
        self.output = output
        self.settings = settings
        self.format = None
        self.stream = None
        self.initial = None

    def open(self, fmt):
        self.output.open(fmt)
        self.format = fmt
        self.initial = self.settings.active
        self.stream = None

    def write(self, data):
        active = self.settings.active
        if active is not None or self.stream is not None:
            if self.stream is None:
                # Heavy numeric libraries are loaded only when DSP is used.
                from .eq import EqStream
                self.stream = EqStream(self.format, self.settings.profiles, self.initial)
            data = self.stream.process(data, active)
            if self.stream.bypassed:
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
        self.stream = self.format = self.initial = None
        self.output.close()
