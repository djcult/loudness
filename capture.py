"""Named live ALSA capture inputs, using the shared PyAV PCM pipeline."""

from dataclasses import dataclass
import math
import re
from pathlib import Path

import yaml

from audio.pcm import PcmFormat


@dataclass(frozen=True)
class CaptureSettings:
    capture_device: str
    sample_rate: int = 44100
    channels: int = 2
    format: str = "S16_LE"
    latency_us: int = 20000
    name: str = "Live input"
    gain_db: float = 0.0
    backend: str = "pyav"

    @property
    def audio_format(self):
        return PcmFormat(self.sample_rate, self.channels,
                         16)

# Names share the command namespace with built-in sources and transport commands.
RESERVED_IDS = frozenset({
    "capture", "device", "qobuz", "radio", "switching", "stopped", "source", "state",
    "queue", "play", "pause", "next", "prev", "previous", "seek", "dsp",
    "titles", "refresh", "session-check", "display", "logs", "progress",
    "clear", "quit",
})


def load_capture(path: Path):
    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict) or set(data) != {"devices"} or not isinstance(data["devices"], dict):
        raise ValueError("Capture configuration must contain a devices mapping")
    devices = {}
    for key, value in data["devices"].items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", key) or key in RESERVED_IDS:
            raise ValueError(f"Invalid or reserved capture ID: {key!r}")
        if not isinstance(value, dict):
            raise ValueError(f"Capture device {key} must be a mapping")
        try:
            settings = CaptureSettings(**value)
        except TypeError as exc:
            raise ValueError(f"Invalid capture settings for {key}") from exc
        if not isinstance(settings.name, str) or not settings.name.strip():
            raise ValueError(f"Capture name for {key} must be non-empty")
        if not isinstance(settings.capture_device, str) or not settings.capture_device.startswith(("hw:", "plughw:")):
            raise ValueError("capture_device must be an explicit ALSA hw: or plughw: device")
        for field, low, high in (("sample_rate", 8000, 384000), ("channels", 1, 32),
                                 ("latency_us", 1000, 2000000)):
            number = getattr(settings, field)
            if type(number) is not int or not low <= number <= high:
                raise ValueError(f"Capture {field} must be an integer between {low} and {high}")
        if settings.backend != "pyav":
            raise ValueError("Capture now uses PyAV only; remove backend or set backend: pyav")
        if settings.format != "S16_LE" or settings.channels not in (1, 2):
            raise ValueError("PyAV capture requires S16_LE mono or stereo")
        gain = settings.gain_db
        if (type(gain) not in (int, float) or not math.isfinite(gain)
                or not -24 <= gain <= 6 or not math.isclose(gain * 10, round(gain * 10), abs_tol=1e-8)):
            raise ValueError("Capture gain_db must be -24 to +6 dB in 0.1 dB steps")
        devices[key] = settings
    return devices


def capture_settings(default_path: Path, override=None):
    """No config means no live inputs; an explicitly requested file must exist."""
    path = override if override is not None else default_path
    return load_capture(path) if override is not None or path.exists() else {}
