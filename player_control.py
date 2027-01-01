"""Internal player control, source adapters and latest-state subscriptions."""

import asyncio
import importlib
import logging
from contextlib import asynccontextmanager

from control_model import Action, CommandResult, MediaSource, PlayerState, QueueItem, SourceState, Status, Track, VolumeRouter


log = logging.getLogger("loudness.control")


class QobuzMediaSource:
    """The local renderer supplies playback facts; Connect supplies queue and commands."""

    def __init__(self, manager, service, backend):
        self.manager = manager
        self.service = service
        self.backend = backend

    def snapshot(self):
        backend = self.backend()
        status, track, position, fmt = (backend.local_state() if backend else
                                       (Status.UNAVAILABLE, None, None, None))
        controller = self.service.get_controller()
        queue_known = controller is not None and controller.version is not None
        queue = tuple(QueueItem(str(item), controller.tracks.get(track_id, Track(str(track_id))))
                      for item, track_id in controller.rows) if queue_known else ()
        # The shared-session queue can be available independently of local audio ownership.
        available = (controller is not None and controller.transport_available
                     and self.manager.renderer_session() is not None)
        current = (str(controller.current) if available and queue_known
                   and any(item.id == str(controller.current) for item in queue) else None)
        return SourceState("qobuz", status, frozenset(Action), available,
                           track, position, fmt, queue, queue_known, current)

    async def select(self, preset=None):
        if preset is not None:
            return CommandResult(False, "Qobuz does not use radio presets.")
        return await self.manager.select_qobuz()

    async def execute(self, action, position_ms=None):
        async with self.manager.lock:
            if not self.manager.qobuz_allowed():
                return CommandResult(False, "Qobuz is not selected")
            if self.manager.renderer_session() is None:
                return CommandResult(False, "Select the configured Loudness renderer in the Qobuz app first.")
            return await self.service.transport(action, position_ms)

    async def diagnostic(self, command):
        await self.service.command(command)


class RadioMediaSource:
    def __init__(self, manager):
        self.manager = manager

    def snapshot(self):
        m = self.manager
        items = tuple(QueueItem(key, Track(key, resource.title, artwork_url=resource.artwork_url))
                      for key, resource in m.stations.items())
        resource = m.radio_resource
        track = (Track(m.station or "runtime-radio", resource.title, artwork_url=resource.artwork_url)
                 if resource is not None else None)
        capabilities = {Action.PLAY, Action.PAUSE}
        if m.station is not None:
            capabilities.update((Action.NEXT, Action.PREVIOUS))
        fmt = m.radio_player.audio_format if m.radio_status is Status.PLAYING else None
        return SourceState("radio", m.radio_status,
                           frozenset(capabilities),
                           resource is not None, track, None, fmt, items, True, m.station)

    async def select(self, preset=None):
        if preset is None:
            return CommandResult(False, "Select radio with a preset or HTTP(S) URL.")
        return await self.manager.select_radio(preset)

    async def execute(self, action, position_ms=None):
        return await self.manager.radio_transport(action)


class CaptureMediaSource:
    def __init__(self, manager):
        self.manager = manager

    def snapshot(self):
        loop = self.manager.capture
        key = self.manager.capture_id
        return SourceState("capture", loop.status if loop else Status.STOPPED,
                           frozenset({Action.PLAY, Action.PAUSE}), loop is not None,
                           Track(key, loop.settings.name) if loop else None, None,
                           loop.settings.audio_format if loop and loop.status is Status.PLAYING else None,
                           current_item_id=key)

    async def select(self, preset=None):
        if preset is None:
            return CommandResult(False, "Select capture with a device ID.")
        return await self.manager.select_capture(preset)

    async def execute(self, action, position_ms=None):
        return await self.manager.capture_transport(action)


class PlayerController:
    """One in-process API for any endpoint. A command addresses the selected source."""

    def __init__(self, manager, qobuz: QobuzMediaSource, volume_controllers=None, volume_target="auto"):
        self.manager = manager
        self.sources: dict[str, MediaSource] = {
            "qobuz": qobuz, "radio": RadioMediaSource(manager)
        }
        if manager.capture_devices:
            self.sources["capture"] = CaptureMediaSource(manager)
        self._qobuz = qobuz
        self._subscribers = set()
        self._last = None
        self._commands = asyncio.Lock()
        self.volume = VolumeRouter(volume_controllers, volume_target)
        self._applied_dsp_volume_steps = {}
        self._volume_adjustment_lock = asyncio.Lock()
        self._observed_volume_controller = self.volume.selected_name

    def get_state(self):
        active = self.manager.active
        source = self.sources.get(active)
        snapshot = (source.snapshot() if source else
                    SourceState(active, Status.SWITCHING if active == "switching" else Status.STOPPED))
        dsp = self.manager.dsp
        return PlayerState(snapshot, tuple(self.sources), dsp.selected if dsp else None,
                           dsp.enabled if dsp else False, tuple(dsp.profiles) if dsp else ())

    def source_state(self, source):
        return self.sources[source].snapshot()

    def _publish(self):
        state = self.get_state()
        if state == self._last:
            return
        self._last = state
        for queue in self._subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(state)

    @asynccontextmanager
    async def subscribe(self):
        """Receive initial state and latest changes; slow endpoints never block audio."""
        queue = asyncio.Queue(maxsize=1)
        self._publish()
        self._subscribers.add(queue)
        queue.put_nowait(self.get_state())
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    async def observe(self, interval=.25):
        # Read existing authoritative state at a bounded rate; no extra network
        # requests and no callbacks on the native audio worker. Reconcile profile
        # offsets only when automatic/explicit controller availability changes.
        while True:
            selected_volume_controller = self.volume.selected_name
            if selected_volume_controller != self._observed_volume_controller:
                self._observed_volume_controller = selected_volume_controller
                log.debug("Volume controller changed to %s", selected_volume_controller)
                result = await self.sync_dsp_volume_adjustment()
                if not result.accepted:
                    log.warning("DSP volume adjustment unavailable after controller change.")
            self._publish()
            await asyncio.sleep(interval)

    async def execute(self, action: Action, position_ms=None):
        async with self._commands:
            try:
                source = self.sources.get(self.manager.active)
                if source is None or action not in source.snapshot().capabilities:
                    return CommandResult(False, "Command unsupported by the active source.")
                if action is Action.SEEK and (not isinstance(position_ms, int) or position_ms < 0):
                    return CommandResult(False, "Invalid seek position in milliseconds.")
                return await source.execute(action, position_ms)
            finally:
                self._publish()

    @property
    def volume_available(self):
        return self.volume.available

    def set_volume_target(self, target):
        self.volume.set_target(target)

    async def change_volume(self, steps):
        return await self.volume.change(steps)

    async def play(self): return await self.execute(Action.PLAY)
    async def pause(self): return await self.execute(Action.PAUSE)
    async def next(self): return await self.execute(Action.NEXT)
    async def previous(self): return await self.execute(Action.PREVIOUS)
    async def seek(self, position_ms): return await self.execute(Action.SEEK, position_ms)

    @property
    def capture_devices(self):
        return {key: loop.settings.name for key, loop in self.manager.capture_devices.items()}

    async def select_source(self, source, preset=None):
        async with self._commands:
            try:
                if source in self.manager.capture_devices and preset is None:
                    source, preset = "capture", source
                adapter = self.sources.get(source)
                if adapter is None:
                    if source == "capture":
                        return CommandResult(False, "No capture devices configured (capture.yaml).")
                    return CommandResult(False, "Unknown source.")
                return await adapter.select(preset)
            finally:
                self._publish()

    async def save_radio(self, key, name=None):
        async with self._commands:
            try:
                return await self.manager.save_radio(key, name)
            finally:
                self._publish()

    async def sync_dsp_volume_adjustment(self):
        async with self._volume_adjustment_lock:
            return await self._sync_dsp_volume_adjustment()

    async def _sync_dsp_volume_adjustment(self):
        """Keep profile offsets on the selected backend and remove stale offsets."""
        dsp = self.manager.dsp
        desired = dsp.active_volume_adjustment_steps if dsp is not None else 0
        selected = self.volume.selected_name

        # Remove this profile's offset from any backend that is no longer selected
        # before applying it elsewhere; otherwise auto-routing could double it.
        for name, applied in tuple(self._applied_dsp_volume_steps.items()):
            if name != selected or desired == 0:
                try:
                    result = await self.volume.change_on(name, -applied)
                except Exception as exc:
                    return CommandResult(False, f"Volume adjustment failed ({type(exc).__name__}).")
                if not result.accepted:
                    return result
                del self._applied_dsp_volume_steps[name]

        if desired == 0:
            return CommandResult(True)
        if selected is None:
            return CommandResult(False, "Volume control is unavailable.")
        applied = self._applied_dsp_volume_steps.get(selected, 0)
        delta = desired - applied
        if delta == 0:
            return CommandResult(True)
        try:
            result = await self.volume.change_on(selected, delta)
        except Exception as exc:
            return CommandResult(False, f"Volume adjustment failed ({type(exc).__name__}).")
        if result.accepted:
            self._applied_dsp_volume_steps[selected] = desired
        return result

    async def set_dsp(self, enabled=None, profile=None, component=None):
        async with self._commands:
            dsp = self.manager.dsp
            if dsp is None:
                return CommandResult(False, "DSP unavailable.")
            if component is not None:
                try:
                    profile, enabled = dsp.component_selection(component, enabled)
                except ValueError as exc:
                    return CommandResult(False, str(exc))
            if profile is not None and profile not in dsp.profiles:
                return CommandResult(False, "Unknown DSP profile.")
            if enabled is None:
                enabled = True if profile is not None else not dsp.enabled
            if enabled:
                # Lazy imports must not stall the event loop or PCM writer.
                await asyncio.to_thread(importlib.import_module, "audio.eq")
            if profile is not None:
                dsp.selected = profile
            dsp.enabled = enabled
            volume_result = await self.sync_dsp_volume_adjustment()
            self._publish()
            message = f"DSP: {dsp.active or 'off (bit-perfect bypass)'}"
            log.info("%s", message)
            if not volume_result.accepted:
                log.warning("DSP volume adjustment unavailable (%s)", self.volume.target)
                message += f" · volume adjustment unavailable ({self.volume.target})"
            return CommandResult(True, message)

    async def toggle_dsp(self):
        return await self.set_dsp()

    async def qobuz_diagnostic(self, command):
        # Source-specific maintenance is deliberately separate from the
        # common transport interface. Never route play/seek via diagnostics.
        if command not in ("titles", "refresh", "session-check"):
            return CommandResult(False, "Unknown Qobuz diagnostic.")
        await self._qobuz.diagnostic(command)
        self._publish()
        return CommandResult(True)
