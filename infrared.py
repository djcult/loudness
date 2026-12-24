"""Optional IR-Droid RC-5 transmitter used as an amplifier volume backend.

The transmitter is deliberately separate from any IR receiver or playback input.
"""
import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
import shutil

import yaml
from control_model import CommandResult


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class InfraredSettings:
    enabled: bool = False
    device: str = "/dev/lirc0"
    volume_down_code: int = 0x1611
    volume_up_code: int = 0x1610
    press_interval_ms: int = 250


def load_infrared_settings(path):
    with Path(path).open() as file:
        data = yaml.safe_load(file)
    if not isinstance(data, dict):
        raise ValueError("Infrared configuration must be a mapping")
    enabled = data.get("enabled", False)
    device = data.get("device", "/dev/lirc0")
    transmit = data.get("transmit", {})
    if type(enabled) is not bool:
        raise ValueError("infrared enabled must be true or false")
    if not isinstance(device, str) or not device.startswith("/dev/"):
        raise ValueError("infrared device must be a /dev/ path")
    if not isinstance(transmit, dict):
        raise ValueError("infrared transmit must be a mapping")
    down = transmit.get("volume_down", 0x1611)
    up = transmit.get("volume_up", 0x1610)
    for label, code in (("volume_down", down), ("volume_up", up)):
        if type(code) is not int or not 0 <= code <= 0x1F7F:
            raise ValueError(f"transmit {label} must be an RC-5 code from 0 to 0x1f7f")
    interval = data.get("press_interval_ms", 250)
    if type(interval) is not int or not 0 <= interval <= 2000:
        raise ValueError("infrared press_interval_ms must be an integer from 0 to 2000")
    return InfraredSettings(enabled, device, down, up, interval)


class IrAmplifierController:
    """Send configured Audiolab RC-5 volume commands through ir-ctl."""

    def __init__(self, settings):
        self.settings = settings
        self.lock = asyncio.Lock()
        self._last_press_end = None

    def available(self):
        return (self.settings.enabled and Path(self.settings.device).exists()
                and os.access(self.settings.device, os.W_OK)
                and shutil.which("ir-ctl") is not None)

    async def _send_once(self, code):
        process = await asyncio.create_subprocess_exec(
            "ir-ctl", "-d", self.settings.device,
            f"--scancode=rc5:0x{code:04x}",
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            try:
                _, error = await asyncio.wait_for(process.communicate(), 3)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("IR transmitter timed out") from exc
            if process.returncode:
                detail = error.decode(errors="replace").strip()
                raise RuntimeError(detail or "ir-ctl failed")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    async def change(self, steps):
        if type(steps) is not int or steps == 0:
            return CommandResult(False, "IR volume change must be a non-zero integer.")
        if not self.available():
            return CommandResult(False, "IR amplifier volume controller unavailable.")
        code = self.settings.volume_up_code if steps > 0 else self.settings.volume_down_code
        async with self.lock:
            try:
                loop = asyncio.get_running_loop()
                for _ in range(abs(steps)):
                    if self._last_press_end is not None:
                        remaining = self.settings.press_interval_ms / 1000 - (loop.time() - self._last_press_end)
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                    try:
                        await self._send_once(code)
                    finally:
                        self._last_press_end = loop.time()
            except Exception as exc:
                log.warning("IR volume transmission failed (%s)", type(exc).__name__)
                return CommandResult(False, f"IR volume transmission failed ({type(exc).__name__}).")
        log.debug("Sent %d IR volume step(s)", steps)
        return CommandResult(True, f"Sent {abs(steps)} IR volume step(s).")
