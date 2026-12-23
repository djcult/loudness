"""Own source selection and serialise handovers of the physical PCM output."""

import asyncio
import importlib
import logging
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from audio.player import AudioPlayer, PlayableResource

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
        resources[key] = PlayableResource(url, title=station["name"], seekable=False, is_live=True)
    return resources


class SourceManager:
    def __init__(self, pcm, stations, stop_qobuz, renderer_session=lambda: None, dsp=None):
        self.pcm = pcm
        self.dsp = dsp
        self.stations = stations
        self.stop_qobuz = stop_qobuz
        self.renderer_session = renderer_session
        self.radio_session = None
        self.epoch = 0
        self.active = "qobuz"
        self.station = None
        self.radio_player = AudioPlayer(pcm)
        self.radio_task = None
        self.lock = asyncio.Lock()

    def qobuz_allowed(self):
        return self.active == "qobuz"

    def list_stations(self):
        for key, resource in self.stations.items():
            print(f"{'*' if key == self.station and self.active == 'radio' else ' '} {key}: {resource.title}")

    async def _stop_radio(self):
        if self.radio_task:
            if not self.radio_task.done():
                self.radio_task.cancel()
            await asyncio.gather(self.radio_task, return_exceptions=True)
            self.radio_task = None

    async def _start_radio(self, station):
        await self._stop_radio()
        self.station = station
        resource = self.stations[station]

        async def stream():
            try:
                await self.radio_player.play(resource, 0, lambda: print(f"Radio playing: {resource.title}"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("Radio failed: %s (%s)", resource.title, type(exc).__name__)
            else:
                print(f"Radio stream ended: {resource.title}")

        self.radio_task = asyncio.create_task(stream())

    async def select_radio(self, station):
        if station not in self.stations:
            print("Unknown station. Type radio for the preset list.")
            return
        async with self.lock:
            self.epoch += 1
            if self.active != "radio":
                self.active = "switching"
                await self.stop_qobuz()
                self.active = "radio"
                self.radio_session = self.renderer_session()
            await self._start_radio(station)

    async def remote_play(self, epoch, session, valid):
        """Accept a PLAYING instruction received after the radio handover."""
        async with self.lock:
            if epoch != self.epoch or not valid():
                return False
            if self.active == "qobuz":
                return True
            if self.active != "radio" or session != self.radio_session:
                return False
            was_playing = self.radio_task is not None and not self.radio_task.done()
            await self._stop_radio()
            if not valid():
                if was_playing:
                    await self._start_radio(self.station)
                return False
            self.active = "qobuz"
            print("Qobuz Play received. Switched source to Qobuz.")
            return True

    async def select_qobuz(self):
        async with self.lock:
            self.epoch += 1
            await self._stop_radio()
            self.active = "qobuz"
            print("Qobuz selected. Start playback from the app or type play.")

    async def shutdown(self):
        async with self.lock:
            self.epoch += 1
            self.active = "stopped"
            await self._stop_radio()

    async def command(self, line, qobuz_command):
        if self.dsp and (line == "dsp" or line.startswith("dsp ")):
            value = line.removeprefix("dsp").strip()
            if value == "on" or value in self.dsp.profiles or (value == "toggle" and not self.dsp.enabled):
                # Load libraries before changing live audio state, away from
                # both the event loop and the PCM write worker.
                await asyncio.to_thread(importlib.import_module, "audio.eq")
            self.dsp.command(line)
        elif line == "radio":
            self.list_stations()
        elif line.startswith("radio "):
            await self.select_radio(line.split(maxsplit=1)[1])
        elif line == "qobuz":
            await self.select_qobuz()
        elif line == "source":
            print("Source:", self.active, self.station if self.active == "radio" else "")
        elif self.active == "radio" and line in ("play", "pause", "next", "prev"):
            async with self.lock:
                if line == "pause":
                    await self._stop_radio()
                    print("Radio stopped. Play reconnects to the live stream.")
                elif line == "play":
                    if self.radio_task is None or self.radio_task.done():
                        await self._start_radio(self.station)
                else:
                    self.epoch += 1
                    keys = list(self.stations)
                    index = keys.index(self.station)
                    await self._start_radio(keys[(index + (1 if line == "next" else -1)) % len(keys)])
        else:
            await qobuz_command(line)
