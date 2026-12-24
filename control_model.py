"""Source-independent, immutable control contracts. No transport or UI dependencies."""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from audio.pcm import PcmFormat


class Action(str, Enum):
    PLAY = "play"
    PAUSE = "pause"
    NEXT = "next"
    PREVIOUS = "prev"
    SEEK = "seek"


class Status(str, Enum):
    STOPPED = "stopped"
    LOADING = "loading"
    PLAYING = "playing"
    PAUSED = "paused"
    ERROR = "error"
    SWITCHING = "switching"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class CommandResult:
    # Accepted means dispatched, not confirmed by a remote server.
    accepted: bool
    message: str = ""


@dataclass(frozen=True)
class Track:
    id: str
    title: str = ""
    artist: str = ""
    album: str = ""
    artwork_url: str = ""
    duration_ms: int | None = None
    source_sample_rate: int | None = None
    source_bit_depth: int | None = None


@dataclass(frozen=True)
class QueueItem:
    id: str
    track: Track


@dataclass(frozen=True)
class SourceState:
    source: str
    status: Status
    capabilities: frozenset[Action] = frozenset()
    transport_available: bool = False
    track: Track | None = None
    position_ms: int | None = None
    audio_format: PcmFormat | None = None
    queue: tuple[QueueItem, ...] = ()
    queue_known: bool = False
    current_item_id: str | None = None


@dataclass(frozen=True)
class PlayerState:
    active: SourceState
    sources: tuple[str, ...]
    dsp_profile: str | None
    dsp_enabled: bool
    dsp_profiles: tuple[str, ...]


class MediaSource(Protocol):
    def snapshot(self) -> SourceState: ...
    async def select(self, preset: str | None = None) -> CommandResult: ...
    async def execute(self, action: Action, position_ms: int | None = None) -> CommandResult: ...


class VolumeController(Protocol):
    """Optional hardware or player volume control exposed to input endpoints."""

    def available(self) -> bool: ...
    async def change(self, steps: int) -> CommandResult: ...


class VolumeRouter:
    """Select an available volume backend without coupling it to playback."""

    TARGETS = ("auto", "qobuz", "amplifier", "none")

    def __init__(self, controllers=None, target="auto"):
        self.controllers = dict(controllers or {})
        self.set_target(target)

    def set_target(self, target):
        if target not in self.TARGETS:
            raise ValueError("volume target must be auto, qobuz, amplifier or none")
        self.target = target

    @staticmethod
    def _available(controller):
        return controller is not None and controller.available()

    @property
    def selected(self):
        if self.target == "none":
            return None
        if self.target == "auto":
            # Prefer player volume when available; otherwise use the amplifier.
            return next((self.controllers.get(name) for name in ("qobuz", "amplifier")
                         if self._available(self.controllers.get(name))), None)
        controller = self.controllers.get(self.target)
        return controller if self._available(controller) else None

    @property
    def available(self):
        return self.selected is not None

    async def change(self, steps):
        controller = self.selected
        if controller is None:
            return CommandResult(False, "Volume control is unavailable.")
        if type(steps) is not int or steps == 0:
            return CommandResult(False, "Volume change must be a non-zero integer.")
        return await controller.change(steps)
