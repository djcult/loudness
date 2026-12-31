"""Named live ALSA capture inputs, using the system alsaloop executable."""

import asyncio
from dataclasses import dataclass
import logging
import json
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path

import yaml

from audio.pcm import PcmFormat
from control_model import CommandResult, Status

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CaptureSettings:
    capture_device: str
    sample_rate: int = 44100
    channels: int = 2
    format: str = "S16_LE"
    latency_us: int = 20000
    name: str = "Live input"
    gain_db: float = 0.0
    backend: str = "alsaloop"

    @property
    def audio_format(self):
        return PcmFormat(self.sample_rate, self.channels,
                         {"S16_LE": 16, "S24_LE": 24, "S24_3LE": 24, "S32_LE": 32}[self.format])

    def command(self, output_device):
        return ("alsaloop", "-C", self.capture_device, "-P", output_device,
                "-r", str(self.sample_rate), "-c", str(self.channels),
                "-f", self.format, "-t", str(self.latency_us))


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
        if settings.format not in ("S16_LE", "S24_LE", "S24_3LE", "S32_LE"):
            raise ValueError("Capture format must be S16_LE, S24_LE, S24_3LE or S32_LE")
        if settings.backend not in ("alsaloop", "pyav"):
            raise ValueError("Capture backend must be alsaloop or pyav")
        if settings.backend == "pyav" and (settings.format != "S16_LE" or settings.channels not in (1, 2)):
            raise ValueError("Experimental PyAV capture requires S16_LE mono or stereo")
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


class SoftvolRoute:
    """Private ALSA config for one gain-enabled child, never global ALSA config."""

    PCM = "loudness_capture_gain"
    CONTROL = "Loudness Capture Gain Playback Volume"

    def __init__(self, settings, output_device):
        self.settings = settings
        self.output_device = output_device
        self.directory = None
        self.env = None

    def prepare(self):
        match = re.match(r"^hw:(?:CARD=)?([A-Za-z0-9_-]+)(?:,|$)", self.output_device)
        if not match:
            raise ValueError("Cannot resolve playback card for capture gain")
        card = match.group(1)
        base = os.environ.get("ALSA_CONFIG_PATH", "/usr/share/alsa/alsa.conf")
        if not Path(base).is_absolute() or any(c in base for c in "<>\n\r"):
            raise ValueError("Unsupported ALSA_CONFIG_PATH for capture gain")
        self.directory = tempfile.TemporaryDirectory(prefix="loudness-capture-")
        try:
            config = Path(self.directory.name) / "alsa.conf"
            config.write_text(
                f"<{base}>\n"
                f"pcm.{self.PCM} {{\n"
                f"  type softvol\n"
                f"  slave.pcm {json.dumps(self.output_device)}\n"
                f"  control {{ name {json.dumps(self.CONTROL)} card {json.dumps(card)} count 1 }}\n"
                "  min_dB -30.0\n  max_dB 6.0\n  resolution 361\n}\n"
            )
            self.env = dict(os.environ, ALSA_CONFIG_PATH=str(config))
            # Softvol creates its user mixer element when the PCM is first
            # opened. Prime it with silence, close it, then set the desired
            # value before any live capture samples can reach the DAC.
            fmt = self.settings
            self._run("aplay", "-q", "-D", self.PCM, "-t", "raw",
                      "-r", str(fmt.sample_rate), "-c", str(fmt.channels),
                      "-f", fmt.format, "-d", "1", "/dev/zero")
            # The 361 steps span -30..+6 dB, exactly 0.1 dB per index.
            # Using the raw ALSA control index avoids percentage/dB rounding.
            value = round((30 + fmt.gain_db) * 10)
            self._run("amixer", "-c", card, "cset", f"name='{self.CONTROL}'", str(value))
        except BaseException:
            self.close()
            raise

    def _run(self, *args):
        result = subprocess.run(args, env=self.env, capture_output=True, timeout=8, check=False)
        if result.returncode:
            log.error("Capture gain setup: %s: %s", args[0],
                      result.stderr.decode(errors="replace").strip())
            raise RuntimeError(f"{args[0]} failed (status {result.returncode})")

    def close(self):
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None
        self.env = None


class CaptureLoop:
    """Own and reap exactly one child. The source manager serialises operations."""

    def __init__(self, settings, output_device):
        self.settings = settings
        self.output_device = output_device
        self.process = None
        self.monitor = None
        self.status = Status.STOPPED
        self.stopping = False
        self.gain_route = None

    def _close_gain(self):
        if self.gain_route is not None:
            self.gain_route.close()
            self.gain_route = None

    async def _watch(self, process):
        # Continuously drain stderr so a chatty child cannot block the audio loop.
        while chunk := await process.stderr.read(4096):
            log.warning("Capture alsaloop: %s", chunk.decode(errors="replace").strip())
        code = await process.wait()
        if not self.stopping:
            self.status = Status.ERROR
            self._close_gain()
            log.error("Capture alsaloop exited (status %s)", code)

    async def start(self):
        if self.process is not None:
            if self.process.returncode is None:
                return CommandResult(True, "Capture already running.")
            await self.stop()
        self.status = Status.LOADING
        self.stopping = False
        output_device = self.output_device
        kwargs = {}
        if self.settings.gain_db != 0:
            self.gain_route = SoftvolRoute(self.settings, output_device)
            prepare = asyncio.create_task(asyncio.to_thread(self.gain_route.prepare))
            try:
                await asyncio.shield(prepare)
            except asyncio.CancelledError:
                try:
                    await prepare
                except Exception:
                    pass
                self._close_gain()
                self.status = Status.STOPPED
                raise
            except Exception as exc:
                self._close_gain()
                self.status = Status.ERROR
                log.error("Capture gain unavailable (%s)", exc)
                return CommandResult(False, "Capture gain setup failed. Check logs; no fallback started.")
            output_device = self.gain_route.PCM
            kwargs["env"] = self.gain_route.env
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *self.settings.command(output_device),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE, **kwargs))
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
                self._close_gain()
                self.status = Status.STOPPED
            raise
        except OSError as exc:
            self._close_gain()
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
            log.info("Capture live input started: %s", self.settings.name)
            return CommandResult(True, "Live capture input selected.")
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
                self._close_gain()
                self.status = Status.STOPPED

            cleanup = asyncio.create_task(finish())
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
        else:
            self._close_gain()
            self.status = Status.STOPPED
