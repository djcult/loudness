"""Experimental direct PCM capture using PyAV and the shared DSP output."""
import asyncio
import logging
import os
from pathlib import Path

from .pcm import PcmFormat
from .player import _call
from control_model import CommandResult, Status

log = logging.getLogger(__name__)


def capture_blocks(settings):
    import av
    # Honour explicit overrides; bundled ALSA otherwise uses a build-time path.
    if Path("/usr/share/alsa/alsa.conf").is_file():
        os.environ.setdefault("ALSA_CONFIG_PATH", "/usr/share/alsa/alsa.conf")
        os.environ.setdefault("ALSA_CONFIG_DIR", "/usr/share/alsa")
    target = max(1, settings.sample_rate * settings.latency_us // 1000000)
    stride = settings.channels * 2
    pending = bytearray()
    with av.open(settings.capture_device, format="alsa",
                 options={"sample_rate": str(settings.sample_rate),
                          "channels": str(settings.channels)}) as container:
        for frame in container.decode(audio=0):
            if (frame.sample_rate != settings.sample_rate or
                    frame.layout.nb_channels != settings.channels or frame.format.name != "s16"):
                raise RuntimeError("Unexpected ALSA capture format")
            pending.extend(memoryview(frame.planes[0])[:frame.samples * stride])
            while len(pending) >= target * stride:
                data = bytes(pending[:target * stride])
                del pending[:target * stride]
                yield data


class PyavCapture:
    supports_dsp = True

    def __init__(self, settings, pcm):
        self.settings = settings
        self.pcm = pcm
        self.status = Status.STOPPED
        self.task = None

    async def start(self):
        if self.task is not None and not self.task.done():
            return CommandResult(True, "Capture already running.")
        self.status = Status.LOADING
        self.task = asyncio.create_task(self._run())
        return CommandResult(True, "Opening live PCM capture.")

    async def _run(self):
        blocks = capture_blocks(self.settings)
        opened = False
        try:
            fmt = self.settings.audio_format
            gain = self.settings.gain_db
            if gain:
                import numpy as np
                fmt = PcmFormat(fmt.sample_rate, fmt.channels, 32, source_bits=16,
                                source_codec="pcm_s16le")
                factor = 65536 * 10 ** (gain / 20)
            while (data := await _call(next, blocks, None)) is not None:
                if not opened:
                    opened = True
                    await _call(self.pcm.open, fmt)
                if gain:
                    samples = np.frombuffer(data, dtype="<i2").astype(np.float64) * factor
                    if (samples > 2147483647).any() or (samples < -2147483648).any():
                        # Avoid logging every 20 ms during sustained overload.
                        if not getattr(self, "_gain_clipped", False):
                            log.warning("Capture input gain clipping")
                        self._gain_clipped = True
                    else:
                        self._gain_clipped = False
                    data = np.clip(np.rint(samples), -2147483648, 2147483647).astype("<i4").tobytes()
                await _call(self.pcm.write, data)
                self.status = Status.PLAYING
            raise RuntimeError("Capture ended unexpectedly")
        except asyncio.CancelledError:
            raise
        except Exception:
            self.status = Status.ERROR
            log.exception("PyAV capture failed")
        finally:
            try:
                await _call(blocks.close)
            finally:
                if opened:
                    try:
                        await _call(self.pcm.drop)
                    finally:
                        await _call(self.pcm.close)

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.status = Status.STOPPED
