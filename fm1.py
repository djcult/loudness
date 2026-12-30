"""Optional live USB audio source, using the system alsaloop executable."""

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path

import yaml

from audio.pcm import PcmFormat
from control_model import CommandResult, Status

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Fm1Settings:
    capture_device: str
    sample_rate: int = 44100
    channels: int = 2
    format: str = "S16_LE"
    latency_us: int = 20000

    @property
    def audio_format(self):
        return PcmFormat(self.sample_rate, self.channels,
                         {"S16_LE": 16, "S24_LE": 24, "S24_3LE": 24, "S32_LE": 32}[self.format])

    def command(self, output_device):
        return ("alsaloop", "-C", self.capture_device, "-P", output_device,
                "-r", str(self.sample_rate), "-c", str(self.channels),
                "-f", self.format, "-t", str(self.latency_us))


def load_fm1(path: Path):
    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("FM-1 configuration must be a mapping")
    settings = Fm1Settings(**data)
    if not isinstance(settings.capture_device, str) or not settings.capture_device.startswith(("hw:", "plughw:")):
        raise ValueError("FM-1 capture_device must be an explicit ALSA hw: or plughw: device")
    for name, low, high in (("sample_rate", 8000, 384000), ("channels", 1, 32),
                            ("latency_us", 1000, 2000000)):
        value = getattr(settings, name)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"FM-1 {name} must be an integer between {low} and {high}")
    if settings.format not in ("S16_LE", "S24_LE", "S24_3LE", "S32_LE"):
        raise ValueError("FM-1 format must be S16_LE, S24_LE, S24_3LE or S32_LE")
    return settings


class Fm1Loop:
    """Own and reap exactly one child. The source manager serialises operations."""

    def __init__(self, settings, output_device):
        self.settings = settings
        self.output_device = output_device
        self.process = None
        self.monitor = None
        self.status = Status.STOPPED
        self.stopping = False

    async def _watch(self, process):
        # Continuously drain stderr so a chatty child cannot block the audio loop.
        while chunk := await process.stderr.read(4096):
            log.warning("FM-1 alsaloop: %s", chunk.decode(errors="replace").strip())
        code = await process.wait()
        if not self.stopping:
            self.status = Status.ERROR
            log.error("FM-1 alsaloop exited (status %s)", code)

    async def start(self):
        if self.process is not None:
            if self.process.returncode is None:
                return CommandResult(True, "FM-1 already running.")
            await self.stop()
        self.status = Status.LOADING
        self.stopping = False
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *self.settings.command(self.output_device),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE))
        try:
            self.process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            # A cancelled console command must not leave a newly spawned child.
            try:
                self.process = await spawn
            except OSError:
                pass
            if self.process is not None:
                self.monitor = asyncio.create_task(self._watch(self.process))
                await self.stop()
            else:
                self.status = Status.STOPPED
            raise
        except OSError as exc:
            self.status = Status.ERROR
            log.error("Cannot start alsaloop (%s)", type(exc).__name__)
            return CommandResult(False, "Cannot start alsaloop. Install alsa-utils and check logs.")
        self.monitor = asyncio.create_task(self._watch(self.process))
        try:
            # Catch immediate configuration/device errors. Survival is not proof
            # of signal or hardware format; alsaloop owns those details.
            await asyncio.sleep(.25)
            if self.process.returncode is not None:
                await self.monitor
                return CommandResult(False, "alsaloop exited; check logs and ALSA devices.")
            self.status = Status.PLAYING
            log.info("FM-1 live input started")
            return CommandResult(True, "FM-1 live input selected.")
        except asyncio.CancelledError:
            await self.stop()
            raise

    async def stop(self):
        if self.process is not None:
            self.stopping = True
            process = self.process

            async def finish():
                if process.returncode is None:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(process.wait(), 2)
                    except asyncio.TimeoutError:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                        await process.wait()
                if self.monitor is not None:
                    await self.monitor
                self.process = self.monitor = None
                self.status = Status.STOPPED

            cleanup = asyncio.create_task(finish())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
        else:
            self.status = Status.STOPPED
