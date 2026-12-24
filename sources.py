"""Own source selection and serialise handovers of the physical PCM output."""

import asyncio
import logging
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from audio.player import AudioPlayer, PlayableResource
from control_model import Action, CommandResult, Status

log = logging.getLogger(__name__)


def load_stations(path: Path):
    with path.open() as f:
        stations = yaml.safe_load(f)["stations"]
    if not isinstance(stations, dict) or not stations:
        raise ValueError("Configure at least one radio station")
    resources = {}
    for key, station in stations.items():
        if not isinstance(key, str) or not key or key != key.lower() or " " in key:
            raise ValueError("Station IDs must be lowercase single words")
        url = station["url"]
        if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
            raise ValueError(f"Invalid HTTP(S) URL for {key}")
        image_url = station.get("image_url")
        if image_url is None:
            image_url = ""
        if (not isinstance(image_url, str) or (image_url and
                (not image_url.startswith(("http://", "https://"))
                 or not urlsplit(image_url).hostname))):
            raise ValueError(f"Invalid HTTP(S) image_url for {key}")
        buffer_seconds = station.get("buffer_seconds", 0)
        if (type(buffer_seconds) not in (int, float)
                or not 0 <= buffer_seconds <= 60):
            raise ValueError(f"buffer_seconds for {key} must be a number from 0 to 60")
        resources[key] = PlayableResource(url, title=station["name"], seekable=False,
                                          is_live=True, artwork_url=image_url,
                                          buffer_seconds=buffer_seconds)
    return resources


class SourceManager:
    def __init__(self, pcm, stations, stop_qobuz, renderer_session=lambda: None, dsp=None):
        self.pcm = pcm
        self.dsp = dsp
        self.stations = stations
        self.stop_qobuz = stop_qobuz
        self.renderer_session = renderer_session
        self.epoch = 0
        self.active = "qobuz"
        self.station = None
        self.radio_player = AudioPlayer(pcm)
        self.radio_task = None
        self.radio_status = Status.STOPPED
        self.lock = asyncio.Lock()

    def qobuz_allowed(self):
        return self.active == "qobuz"

    async def _stop_radio(self):
        if self.radio_task:
            if not self.radio_task.done():
                self.radio_task.cancel()
            await asyncio.gather(self.radio_task, return_exceptions=True)
            self.radio_task = None
        self.radio_status = Status.STOPPED

    async def _start_radio(self, station):
        await self._stop_radio()
        self.station = station
        resource = self.stations[station]
        self.radio_status = Status.LOADING

        def started():
            self.radio_status = Status.PLAYING
            log.info("Radio playing: %s", resource.title)

        async def stream():
            try:
                await self.radio_player.play(resource, 0, started)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.radio_status = Status.ERROR
                log.error("Radio failed: %s (%s)", resource.title, type(exc).__name__)
            else:
                self.radio_status = Status.STOPPED
                log.info("Radio stream ended: %s", resource.title)

        self.radio_task = asyncio.create_task(stream())

    async def select_radio(self, station):
        if station not in self.stations:
            return CommandResult(False, "Unknown station. Type radio for the preset list.")
        async with self.lock:
            self.epoch += 1
            if self.active != "radio":
                self.active = "switching"
                await self.stop_qobuz()
                self.active = "radio"
            log.info("Selected radio preset %s", station)
            await self._start_radio(station)
            return CommandResult(True, f"Selected radio preset {station}")

    async def remote_play(self, epoch, session, valid):
        """Accept a fresh PLAYING instruction from the currently active renderer."""
        def current():
            # Compare against live ownership, not the connection that was
            # active when radio started. A later reactivation is legitimate.
            return (epoch == self.epoch and valid() and session is not None
                    and self.renderer_session() == session)

        async with self.lock:
            if not current():
                log.debug("Qobuz takeover ignored: renderer ownership or source changed.")
                return False
            if self.active == "qobuz":
                return True
            if self.active != "radio":
                return False
            was_playing = self.radio_task is not None and not self.radio_task.done()
            await self._stop_radio()
            if not current():
                log.debug("Qobuz takeover cancelled: renderer ownership or playback intent changed.")
                if was_playing:
                    await self._start_radio(self.station)
                return False
            self.active = "qobuz"
            log.info("Qobuz Play received. Switched source to Qobuz.")
            return True

    async def select_qobuz(self):
        async with self.lock:
            self.epoch += 1
            await self._stop_radio()
            self.active = "qobuz"
            log.info("Selected Qobuz source")
            return CommandResult(True, "Qobuz selected. Start playback from the app or type play.")

    async def shutdown(self):
        async with self.lock:
            self.epoch += 1
            self.active = "stopped"
            await self._stop_radio()

    async def radio_transport(self, action):
        async with self.lock:
            if self.active != "radio" or self.station is None:
                return CommandResult(False, "Radio is not selected")
            if action is Action.PAUSE:
                await self._stop_radio()
                self.radio_status = Status.PAUSED
                return CommandResult(True, "Radio stopped. Play reconnects to the live stream.")
            if action is Action.PLAY:
                if self.radio_task is None or self.radio_task.done():
                    await self._start_radio(self.station)
            elif action in (Action.NEXT, Action.PREVIOUS):
                self.epoch += 1
                keys = list(self.stations)
                index = keys.index(self.station)
                await self._start_radio(keys[(index + (1 if action is Action.NEXT else -1)) % len(keys)])
            else:
                return CommandResult(False, "Radio does not support seeking")
            return CommandResult(True)
